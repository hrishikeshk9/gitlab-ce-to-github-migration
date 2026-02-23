#!/bin/bash
# ── init-gitlab.sh ─────────────────────────────────
# Waits for GitLab to become healthy, creates a Personal Access Token
# via session-authenticated API, then runs the Python bootstrap to
# populate groups, projects, branches, issues, MRs, and CI configs.
# ───────────────────────────────────────────────────

GITLAB_URL="${GITLAB_URL:-http://gitlab-ce}"

echo "══════════════════════════════════════════════════"
echo "  GitLab Bootstrap — waiting for readiness"
echo "══════════════════════════════════════════════════"

# ── 1. Install requests (already available in python:3.11-slim usually) ─
pip install --quiet requests 2>/dev/null || true

# ── 2. Wait for GitLab to respond (using python, no curl needed) ────────
echo "[init] Waiting for GitLab at ${GITLAB_URL} ..."
python3 -c "
import time, urllib.request, urllib.error, sys
url = '${GITLAB_URL}/users/sign_in'
for attempt in range(1, 121):
    try:
        r = urllib.request.urlopen(url, timeout=5)
        if r.status in (200, 302):
            print(f'[init] GitLab is ready! (attempt {attempt})')
            sys.exit(0)
    except Exception as e:
        pass
    print(f'[init]   attempt {attempt}/120 — sleeping 10s')
    time.sleep(10)
print('[init] ERROR: GitLab did not become ready in 20 minutes')
sys.exit(1)
"
if [ $? -ne 0 ]; then
  echo "[init] FATAL: GitLab never became ready."
  exit 1
fi

# ── 3. Create a Personal Access Token via session-authenticated API ─────
echo "[init] Creating Personal Access Token via session auth …"
python3 -c "
import requests, re, html, sys, urllib.parse

GITLAB_URL = '${GITLAB_URL}'

# 3a. Get sign-in page + CSRF
s = requests.Session()
r = s.get(f'{GITLAB_URL}/users/sign_in')
m = re.search(r'name=\"authenticity_token\"[^>]*value=\"([^\"]+)\"', r.text)
if not m:
    m = re.search(r'<meta\s+name=\"csrf-token\"\s+content=\"([^\"]+)\"', r.text)
if not m:
    print('[init] WARN: Cannot extract CSRF token')
    sys.exit(1)
csrf = html.unescape(m.group(1))

# 3b. Sign in as root
r = s.post(f'{GITLAB_URL}/users/sign_in', data={
    'utf8': '✓',
    'authenticity_token': csrf,
    'user[login]': 'root',
    'user[password]': 'password123',
    'user[remember_me]': '0',
}, allow_redirects=True)
print(f'[init] Sign-in status: {r.status_code}')

# 3c. Create PAT via session-authenticated API
r = s.post(f'{GITLAB_URL}/api/v4/users/1/personal_access_tokens', json={
    'name': 'root_token',
    'scopes': ['api', 'read_repository', 'write_repository', 'read_user'],
    'expires_at': '2027-12-31',
})
print(f'[init] PAT response: {r.status_code}')
if r.status_code in (200, 201):
    token = r.json().get('token', '')
    if token:
        print(f'CREATED_TOKEN={token}')
    else:
        print('[init] WARN: No token in response')
elif r.status_code == 409:
    print('[init] PAT already exists')
else:
    print(f'[init] PAT creation failed: {r.text[:200]}')
" 2>&1 | tee /tmp/pat_output.txt

# Extract the token from the output
CREATED_TOKEN=$(grep '^CREATED_TOKEN=' /tmp/pat_output.txt 2>/dev/null | cut -d= -f2)
if [ -n "${CREATED_TOKEN}" ]; then
  echo "[init] PAT created: ${CREATED_TOKEN}"
  export GITLAB_TOKEN="${CREATED_TOKEN}"
else
  echo "[init] WARN: PAT creation didn't return token. Checking if root_token works …"
  export GITLAB_TOKEN="root_token"
fi

# 3d. Verify the token
python3 -c "
import requests, sys, os
token = os.environ.get('GITLAB_TOKEN', 'root_token')
r = requests.get('${GITLAB_URL}/api/v4/user', headers={'Private-Token': token})
if r.status_code == 200:
    u = r.json()
    print(f'[init] Token verified — logged in as {u[\"username\"]} (id={u[\"id\"]})')
else:
    print(f'[init] ERROR: Token verification failed: HTTP {r.status_code}')
    sys.exit(1)
"
if [ $? -ne 0 ]; then
  echo "[init] FATAL: Cannot authenticate to GitLab API."
  exit 1
fi

export GITLAB_URL
echo "[init] GITLAB_URL=${GITLAB_URL}  GITLAB_TOKEN=${GITLAB_TOKEN}"

# ── 4. Run the bootstrap Python script ─────────────
echo "[init] Running bootstrap …"
python3 /bootstrap_gitlab_ce.py

echo "══════════════════════════════════════════════════"
echo "  Bootstrap complete!"
echo "══════════════════════════════════════════════════"

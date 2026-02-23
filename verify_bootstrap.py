import requests
import os

gitlab_url = os.environ.get('GITLAB_URL', 'http://gitlab.localhost')
gitlab_token = os.environ.get('GITLAB_TOKEN', 'root_token')
headers = {'Private-Token': gitlab_token}

group_name = 'migration-demo-group'
project_prefix = 'demo-project-'
branch_prefix = 'feature-'


def get_group_id():
    resp = requests.get(f'{gitlab_url}/api/v4/groups', headers=headers)
    resp.raise_for_status()
    for group in resp.json():
        if group['name'] == group_name:
            return group['id']
    return None

def get_projects(group_id):
    resp = requests.get(f'{gitlab_url}/api/v4/groups/{group_id}/projects', headers=headers)
    resp.raise_for_status()
    return resp.json()

def get_branches(project_id):
    resp = requests.get(f'{gitlab_url}/api/v4/projects/{project_id}/repository/branches', headers=headers)
    resp.raise_for_status()
    return resp.json()

def has_ci_file(project_id, branch_name):
    resp = requests.get(f'{gitlab_url}/api/v4/projects/{project_id}/repository/files/.gitlab-ci.yml?ref={branch_name}', headers=headers)
    return resp.status_code == 200

def main():
    group_id = get_group_id()
    if not group_id:
        print('Group not found!')
        return
    projects = get_projects(group_id)
    if len(projects) != 10:
        print(f'Expected 10 projects, found {len(projects)}')
    else:
        print('10 projects found.')
    for p in projects:
        branches = get_branches(p['id'])
        if len(branches) < 10:
            print(f'Project {p["name"]}: Expected 10 branches, found {len(branches)}')
        else:
            print(f'Project {p["name"]}: 10 branches found.')
        for b in branches:
            if not has_ci_file(p['id'], b['name']):
                print(f'Project {p["name"]}, Branch {b["name"]}: .gitlab-ci.yml missing!')
            else:
                print(f'Project {p["name"]}, Branch {b["name"]}: .gitlab-ci.yml present.')

if __name__ == '__main__':
    main()

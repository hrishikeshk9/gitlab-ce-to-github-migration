import yaml
from pathlib import Path


class MigrationConfig:
    """
    Loads a YAML config file and provides dict-like access to settings.

    Expected top-level keys: gitlab, github, user_mapping, options, output_dir.
    """

    def __init__(self, config_path: str):
        self.config_path = Path(config_path)
        self.data = self._load()

    def _load(self) -> dict:
        with open(self.config_path, "r") as f:
            return yaml.safe_load(f) or {}

    def get(self, key: str, default=None):
        return self.data.get(key, default)

    def __getitem__(self, key: str):
        return self.data[key]

    def __contains__(self, key: str):
        return key in self.data


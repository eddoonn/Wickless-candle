"""Encrypted checkpoints with optimistic concurrency on a data-only Git branch."""
import base64
import os
import re

BRANCH = "etoro-state"
ROOT = "https://api.github.com/repos/eddoonn/Wickless-candle/contents/"


class Store:
    def __init__(self):
        from cryptography.fernet import Fernet
        self.cipher = Fernet(os.environ["WICKLESS_STATE_KEY"])
        self.headers = {"Authorization": "Bearer " + os.environ["GH_TOKEN"]}
        self.versions = {}

    def read(self, name):
        import requests
        if not re.fullmatch("[a-z0-9-]+", name):
            raise ValueError("Invalid checkpoint")
        reply = requests.get(ROOT + name, params={"ref": BRANCH}, headers=self.headers,
                             allow_redirects=False, timeout=30)
        if reply.status_code == 404:
            self.versions[name] = None
            return None
        if reply.status_code != 200:
            raise RuntimeError(f"Checkpoint read failed ({reply.status_code})")
        data = reply.json()
        plain = self.cipher.decrypt(base64.b64decode(data["content"]))
        label, raw = plain.split(b"\n", 1)
        if label != name.encode():
            raise RuntimeError("Checkpoint identity mismatch")
        self.versions[name] = data["sha"]
        return raw

    def write(self, name, raw):
        import requests
        token = self.cipher.encrypt(name.encode() + b"\n" + raw)
        if len(token) >= 1000000:
            raise ValueError("Checkpoint too large")
        body = {"branch": BRANCH, "message": "Update encrypted Wickless checkpoint",
                "content": base64.b64encode(token).decode()}
        if self.versions[name]:
            body["sha"] = self.versions[name]
        reply = requests.put(ROOT + name, json=body, headers=self.headers,
                             allow_redirects=False, timeout=30)
        if reply.status_code not in (200, 201):
            raise RuntimeError(f"Checkpoint conflict or write failed ({reply.status_code})")
        self.versions[name] = reply.json()["content"]["sha"]

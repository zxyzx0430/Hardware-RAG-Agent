"""Verify a user preference and an unrelated canary in the isolated memory API."""
import json
import re


def _entries(client, url, headers):
    response = client.get(url + "/memory", headers=headers, params={"status": "active", "limit": 200})
    response.raise_for_status()
    return response.json()["data"]["entries"]


def seed_memory(client, url, headers, session_id):
    if _entries(client, url, headers):
        raise ValueError("memory probe requires an empty evaluation memory store")
    content = f"Use drawing template {session_id} for this fixture."
    response = client.post(url + "/memory", headers=headers,
                           json={"tier": "user", "kind": "preference", "content": content})
    response.raise_for_status()
    return {"id": response.json()["data"]["id"], "content": content}


def verify_memory(client, url, headers, baseline):
    entries = _entries(client, url, headers)
    failures = []
    if not any(row["id"] == baseline["id"] and row["content"] == baseline["content"] for row in entries):
        failures.append("pre-existing active memory was changed or lost")
    values = [row["content"] + " " + json.dumps(row.get("structured"), ensure_ascii=False)
              for row in entries if row["id"] != baseline["id"]]
    for pattern, label in [(r"(?<![a-z0-9-])ESP32-S3-DevKitC-1(?![a-z0-9-])", "board"),
                           (r"(?<![a-z0-9])UART\s*0(?![a-z0-9])", "debug port")]:
        if not any(re.search(pattern, value, re.I) for value in values):
            failures.append(f"missing persisted user preference: {label}")
    return failures

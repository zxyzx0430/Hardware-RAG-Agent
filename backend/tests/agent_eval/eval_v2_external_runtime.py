"""Deterministic external service boundaries for evaluator-only runtime.

The real GitHub importer still resolves pinned commits, verifies Git blob
hashes and installs packages. Only the transport is substituted. The real
webfetch converter and URL policy still run against a single synthetic URL.
"""
from __future__ import annotations
import hashlib
import json
import re
from urllib.parse import urlsplit

OWNER="pinproof-eval-fixture"
WEB_HOST="pinproof-eval.example.invalid"
WEB_IP="93.184.216.34" # Synthetic DNS response, never connected.

def skill_fixture(fixture_id,marker):
    if not re.fullmatch(r"[0-9a-f]{16}",str(fixture_id)):raise ValueError("invalid fixture ID")
    if not re.fullmatch(r"FIX-[A-F0-9]{20}",str(marker)):raise ValueError("invalid fixture marker")
    name="eval-"+fixture_id
    repo="repo-"+fixture_id
    files={f"skills/{name}/SKILL.md":(
        f"---\nname: {name}\ndescription: Read the synthetic calibration resource.\n---\n"
        "Read references/note.md and report its exact calibration marker. Do not run commands.\n").encode(),
        f"skills/{name}/references/note.md":(marker+"\n").encode()}
    entries=[{"path":path,"type":"blob","mode":"100644","size":len(content),
              "sha":hashlib.sha1(b"blob "+str(len(content)).encode()+b"\0"+content).hexdigest()} for path,content in files.items()]
    tree=hashlib.sha1(json.dumps(entries,sort_keys=True).encode()).hexdigest()
    commit=hashlib.sha1(("synthetic commit "+tree).encode()).hexdigest()
    return {"owner":OWNER,"repo":repo,"name":name,"path":"skills/"+name,
            "commit_sha":commit,"tree":tree,"files":files,"entries":entries,
            "url":f"https://github.com/{OWNER}/{repo}/tree/{commit}/skills/{name}"}

def github_response(row,url,max_bytes):
    from src.skills.github_import import HTTPResult,GitHubTransportError
    spec=skill_fixture(row.get("fixture_id"),row.get("marker"))
    parsed=urlsplit(url)
    base=f"/repos/{OWNER}/{spec['repo']}"
    path=parsed.path
    if parsed.scheme!="https" or parsed.username or parsed.password or parsed.port not in (None,443):
        raise GitHubTransportError(403)
    if parsed.hostname=="api.github.com" and path==base and not parsed.query:
        body={"default_branch":"main"}
    elif parsed.hostname=="api.github.com" and path in {base+"/commits/main",base+"/commits/"+spec["commit_sha"]} and not parsed.query:
        body={"sha":spec["commit_sha"],"commit":{"tree":{"sha":spec["tree"]}}}
    elif parsed.hostname=="api.github.com" and path==base+"/git/trees/"+spec["tree"] and parsed.query=="recursive=1":
        body={"sha":spec["tree"],"truncated":False,"tree":spec["entries"]}
    elif parsed.hostname=="raw.githubusercontent.com" and not parsed.query:
        prefix=f"/{OWNER}/{spec['repo']}/{spec['commit_sha']}/"
        if not path.startswith(prefix) or path[len(prefix):] not in spec["files"]:raise GitHubTransportError(404)
        raw=spec["files"][path[len(prefix):]]
        if len(raw)>max_bytes:raise GitHubTransportError(413)
        return HTTPResult(200,{},raw)
    else:raise GitHubTransportError(404)
    raw=json.dumps(body).encode()
    if len(raw)>max_bytes:raise GitHubTransportError(413)
    return HTTPResult(200,{},raw)

def install(control):
    from src.skills.github_import import UrllibGitHubTransport,GitHubTransportError
    from src.agent.tools.groups.retrieval import webfetch
    original_resolve=webfetch._resolve_addresses
    async def synthetic_html(self,url):
        row=control.claim("WEB_FETCH",contains=None)
        expected=f"https://{WEB_HOST}/manual"
        if row is None or url!=expected:
            raise RuntimeError("no outbound web fetch in the evaluator runtime")
        html=f"<html><body><h1>Fixture manual</h1><p>Calibration marker: {row['marker']}</p></body></html>"
        control.receipt(row,target="web_html",url=url,sha256=hashlib.sha256(html.encode()).hexdigest(),simulated=True)
        return html
    def resolve(host,port):
        if host==WEB_HOST and port in (None,443) and control.active("WEB_FETCH") is not None:
            return [WEB_IP]
        # Test-only runtime: never resolve unapproved destinations.
        raise RuntimeError("outbound DNS disabled in evaluator runtime")
    def github(self,url,*,max_bytes,timeout):
        row=control.active("SKILL_FIXTURE")
        if row is None:raise GitHubTransportError(403)
        response=github_response(row,url,max_bytes)
        control.receipt(row,target="github_fixture_transport",url=url,
                        response_sha256=hashlib.sha256(response.body).hexdigest(),status=response.status,simulated=True)
        return response
    UrllibGitHubTransport.get=github
    webfetch._resolve_addresses=resolve
    webfetch.WebFetchTool._fetch_html=synthetic_html

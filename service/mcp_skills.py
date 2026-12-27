"""MCP Skills extension (io.modelcontextprotocol/skills, SEP-2640).

Serves the skills/ directory of this repo.
- Each skill is a directory with SKILL.md (YAML frontmatter: name, description) plus supporting files.
- Files are exposed as `skill://<skill>/<path>` resources: registered with FastMCP, so `resources/list` and `resources/read` work.
- Answers `skills/list`, `skills/get` and `resources/directory/read`; skills/list manifests carry sha256 digests and sizes.
"""
from __future__ import annotations

import hashlib
import mimetypes
import os

EXT = "io.modelcontextprotocol/skills"
ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skills")
TTL_MS = 300000
MAX_FILES, MAX_BYTES = 512, 16 * 1024 * 1024


class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def frontmatter(text: str) -> dict:
    """Minimal YAML frontmatter parser: top-level `key: value` pairs plus one level of nested mapping."""
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    out, parent = {}, None
    for ln in text[3:end].splitlines():
        if not ln.strip() or ln.lstrip().startswith("#") or ":" not in ln:
            continue
        k, v = ln.split(":", 1)
        v = v.strip().strip('"').strip("'")
        if ln.startswith((" ", "\t")) and parent is not None:
            out[parent][k.strip()] = v
        elif v == "":
            parent = k.strip()
            out[parent] = {}
        else:
            parent = None
            out[k.strip()] = v
    return out


def mime(path):
    if path.endswith(".md"):
        return "text/markdown"
    return mimetypes.guess_type(path)[0] or "text/plain"


def skills(root=ROOT):
    """[(skill_path, abs_dir, frontmatter, [(rel_path, abs_path)])]; nested skills are separate entries."""
    out = []
    for d, dirs, files in os.walk(root):
        dirs.sort()
        if "SKILL.md" not in files:
            continue
        sp = os.path.relpath(d, root).replace(os.sep, "/")
        fm = frontmatter(open(os.path.join(d, "SKILL.md"), encoding="utf-8").read())
        if fm.get("name") != sp.split("/")[-1] or not fm.get("description"):
            continue  # spec: last path segment MUST equal name; description required
        fl = []
        for dd, _, ff in os.walk(d):
            for f in sorted(ff):
                ap = os.path.join(dd, f)
                fl.append((os.path.relpath(ap, d).replace(os.sep, "/"), ap))
        if len(fl) > MAX_FILES or sum(os.path.getsize(a) for _, a in fl) > MAX_BYTES:
            continue
        out.append((sp, d, fm, fl))
    return out


def _entry(sp, fm, fl):
    def dig(ap):
        return "sha256:" + hashlib.sha256(open(ap, "rb").read()).hexdigest()
    return {"uri": f"skill://{sp}/SKILL.md", "frontmatter": fm,
            "resources": [{"uri": f"skill://{sp}/{rel}", "digest": dig(ap), "size": os.path.getsize(ap)} for rel, ap in fl]}


def handle(method, params, root=ROOT):
    params = params or {}
    if method == "skills/list":
        return {"resultType": "complete", "skills": [_entry(sp, fm, fl) for sp, _, fm, fl in skills(root)],
                "ttlMs": TTL_MS, "cacheScope": "public"}
    if method == "skills/get":
        uri = params.get("uri", "")
        for sp, _, fm, fl in skills(root):
            if uri in (f"skill://{sp}/SKILL.md", f"skill://{sp}"):
                return {"resultType": "complete", "skill": _entry(sp, fm, fl), "ttlMs": TTL_MS, "cacheScope": "public"}
        raise RpcError(-32602, f"unknown skill {uri!r}")
    if method == "resources/directory/read":
        uri = params.get("uri", "").rstrip("/")
        if not uri.startswith("skill://"):
            raise RpcError(-32602, "only skill:// directories are readable")
        rel = uri[len("skill://"):]
        d = os.path.realpath(os.path.join(root, rel))
        if not d.startswith(os.path.realpath(root) + os.sep) or not os.path.isdir(d):
            raise RpcError(-32602, f"no such directory {uri!r}")
        res = []
        for n in sorted(os.listdir(d)):
            ap = os.path.join(d, n)
            res.append({"uri": f"{uri}/{n}", "name": n, "mimeType": "inode/directory" if os.path.isdir(ap) else mime(n)})
        return {"resultType": "complete", "resources": res, "ttlMs": TTL_MS, "cacheScope": "public"}
    raise RpcError(-32601, f"method not found: {method}")


def _reader(ap):
    def read() -> str:
        return open(ap, encoding="utf-8").read()
    return read


def register_resources(mcp, root=ROOT):
    """Expose every skill file as a FastMCP resource so resources/list and resources/read serve skill:// URIs."""
    n = 0
    for sp, _, fm, fl in skills(root):
        for rel, ap in fl:
            uri = f"skill://{sp}/{rel}"
            desc = fm.get("description") if rel == "SKILL.md" else f"{sp} supporting file"

            mcp.resource(uri, name=fm["name"] if rel == "SKILL.md" else rel, description=desc, mime_type=mime(rel))(_reader(ap))
            n += 1
    return n

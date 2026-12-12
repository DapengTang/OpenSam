"""Local, human-confirmed proposals for one to four clean tracked text files.

Only the board chooses the project and file. Agents supply literal replacements,
never paths, commands or patches for an external interpreter. Callers serialize
applications under the board write lock and verify task scope and approval.
"""

from __future__ import annotations

import ctypes
import difflib
import errno
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import wraps
from pathlib import Path

from .memory_models import redact_memory
from .workspace_access import DENY_PATTERNS, WorkspaceAccessPolicy

MAX_FILE = 32 * 1024
MAX_REPLY = 12 * 1024
_UNSAFE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff\ufeff]|\r(?!\n)"
)
_PROTECTED = re.compile(
    r"(^|/)(?:agents\.md|claude\.md|gemini\.md|config\.yml|project_context\.yaml|"
    r"secrets?|credentials?|passwords?|tokens?|keychain|auth|private)(?:[./_-]|$)"
    r"|\.(?:key|pem|p12|pfx|jks|gpg|env|mobileprovision|db|sqlite\d*)$"
)
_INVALID = "修改提案格式无效，请退回重做。需提交摘要和 1 至 12 处原文唯一的替换。"
_CONFLICT = "目标文件或 Git 基线已变化，请保留本地修改，核对项目后重新生成提案。"
_METADATA = "此文件有特殊权限、标记或扩展属性，无法保证原样保留。请在项目中手动处理。"
_INTEGRITY = "提案与复核时的差异不一致，请刷新并重新核对。"


class PatchError(Exception):
    """A public, non-sensitive reason for rejecting a proposal."""


@dataclass(frozen=True)
class Proposal:
    summary: str
    diff: str
    digest: str
    edits: str


def _checked(fn):
    @wraps(fn)
    def call(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            RuntimeError,
            subprocess.SubprocessError,
        ):
            raise PatchError(
                "无法核对文件、Git 仓库或提案。请检查项目目录、权限和 Git 安装后重试。"
            ) from None

    return call


def _encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _restricted(text):
    return _UNSAFE.search(text) or not redact_memory(text)


def _validate(root, path):
    if (
        not root.is_absolute()
        or root.resolve(strict=True) != root
        or not path
        or len(path) > 512
        or any(
            not re.fullmatch(r"[\w+@-][\w .+@-]*", part) or part.endswith((" ", "."))
            for part in path.split("/")
        )
    ):
        raise PatchError(
            "请填写 Git 项目内的相对文件路径，不能含隐藏目录、链接或特殊路径。"
        )
    name = path.casefold()
    policy = WorkspaceAccessPolicy(project=root)
    if (
        not policy.allows(path)
        or _PROTECTED.search(name)
        or _restricted(path)
        or any(key.casefold() in name for key in DENY_PATTERNS)
        or Path(name).name in {s.casefold() for s in policy.settings.private_files}
    ):
        raise PatchError("该文件受项目策略保护或可能包含凭据，请选择普通源文件或文档。")


def _git(root, *args):
    # Read tree/index metadata only. No diff/status, textconv or clean/smudge filters.
    return subprocess.run(
        [
            "/usr/bin/git",
            "--literal-pathspecs",
            "--no-optional-locks",
            "--no-replace-objects",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        env={
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_ALLOW_PROTOCOL": "",
            "GIT_TERMINAL_PROMPT": "0",
        },
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=3,
    ).stdout


def _repository(root, path):
    metadata = root / ".git"
    if metadata.is_symlink() or not (metadata.is_dir() or metadata.is_file()):
        raise PatchError("请在项目工作区选择 Git 仓库根目录。")
    info = metadata.stat()
    top, head = _git(root, "rev-parse", "--show-toplevel", "HEAD").decode().splitlines()
    if Path(top) != root or not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", head):
        raise PatchError(_CONFLICT)
    entry = _git(root, "ls-files", "--stage", "-z", "--", path)
    match = re.fullmatch(
        rb"(100644|100755) ([a-f0-9]+) 0\t" + re.escape(path.encode()) + b"\0", entry
    )
    if not match:
        raise PatchError("目标需是已纳入 Git 且没有冲突的单个普通文件。")
    mode, oid = match.groups()
    if (
        _git(root, "ls-tree", "-z", head, "--", path)
        != mode + b" blob " + oid + b"\t" + path.encode() + b"\0"
    ):
        raise PatchError(_CONFLICT)
    return [info.st_dev, info.st_ino, head, mode.decode(), oid.decode()]


def _metadata(fd, st):
    """Reject metadata that atomic replacement would silently discard."""
    if getattr(st, "st_flags", 0):
        raise PatchError(_METADATA)
    if sys.platform != "darwin":
        if not hasattr(os, "listxattr") or os.listxattr(fd):
            raise PatchError(_METADATA)
        return None

    # Darwin's Python lacks listxattr and ACL APIs. Use the open descriptor so
    # that a path swap cannot redirect the check. No extended ACL yields ENOENT.
    libc = ctypes.CDLL(None, use_errno=True)
    libc.acl_get_fd_np.restype = ctypes.c_void_p
    ctypes.set_errno(0)
    acl = libc.acl_get_fd_np(fd, 0x100)  # ACL_TYPE_EXTENDED in sys/acl.h
    if acl:
        libc.acl_free(ctypes.c_void_p(acl))
        raise PatchError(_METADATA)
    if ctypes.get_errno() != errno.ENOENT:
        raise PatchError(_METADATA)
    names = ctypes.create_string_buffer(256)
    libc.flistxattr.restype = ctypes.c_ssize_t
    count = libc.flistxattr(fd, names, len(names), 0)
    if count == 0:
        return None
    # macOS often sets provenance itself, including for newly created files.
    # Compare it in memory, without attempting to write this protected attribute.
    if count < 0 or names.raw[:count] != b"com.apple.provenance\0":
        raise PatchError(_METADATA)
    value = ctypes.create_string_buffer(256)
    libc.fgetxattr.restype = ctypes.c_ssize_t
    size = libc.fgetxattr(fd, names, value, len(value), 0, 0)
    if size <= 0:
        raise PatchError(_METADATA)
    return value.raw[:size]


def _read(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_nlink != 1
            or st.st_uid != os.geteuid()
            or st.st_mode & 0o7000
            or not st.st_mode & stat.S_IWUSR
        ):
            raise PatchError("请选择本人可写的普通文件，不支持共享硬链接或受保护文件。")
        provenance = _metadata(fd, st)
        data = stream.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise PatchError("文件超过 32 KiB，请选择较小的文本文件。")
    try:
        text = data.decode()
    except UnicodeDecodeError:
        raise PatchError("请选择 UTF-8 文本文件。") from None
    if _restricted(text):
        raise PatchError(
            "文件包含敏感信息、不可见控制字符或没有可替换内容。请改选其他文件。"
        )
    return text, st, provenance


@contextmanager
def _snapshot(root, path, *, pinned=None, target=None):
    root = Path(root)
    _validate(root, path)
    with ExitStack() as stack:
        # Anchor each path component. A renamed or swapped link must never
        # redirect the temporary file or replacement outside this directory.
        directory = None
        for depth, part in enumerate((root / path).parent.parts, start=1):
            directory = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
            )
            stack.callback(os.close, directory)
            if depth > len(root.parts):
                try:
                    os.stat(".git", dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise PatchError("文件位于嵌套仓库，请先切换到该项目。")
        parent = os.fstat(directory)
        name = Path(path).name
        # Avoid a recursive Git listing or opening a device for an invalid target.
        if not stat.S_ISREG(
            os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
        ):
            raise PatchError("目标必须是普通文件，不支持目录、链接或设备。")
        repo = _repository(root, path)
        text, st, provenance = _read(directory, name)
        mode = stat.S_IMODE(st.st_mode)
        after = target == _sha(text)
        if not after:
            data = text.encode()
            blob = hashlib.new(
                "sha1" if len(repo[-1]) == 40 else "sha256",
                b"blob %d\0" % len(data) + data,
            ).hexdigest()
            if blob != repo[-1] or bool(mode & stat.S_IXUSR) != (repo[-2] == "100755"):
                raise PatchError(_CONFLICT)
        base = json.loads(pinned)["base"] if after else _sha(text)
        identity = _encode(
            {
                "root": str(root),
                "path": path,
                "parent": [parent.st_dev, parent.st_ino],
                "git": repo,
                "base": base,
                "mode": mode,
                "group": st.st_gid,
            }
        )
        if pinned is not None and pinned != identity:
            raise PatchError(_CONFLICT)
        yield identity, text, directory, st, provenance


def paths(value):
    names = value.split("\n")
    if not 1 <= len(names) <= 4 or not all(names) or len(set(names)) != len(names):
        raise PatchError("请逐行填写 1 至 4 个不同的文件路径，不留空行。")
    return names


def _group(pin):
    members = json.loads(pin)["files"]
    specs = [json.loads(item) for item in members]
    if not 2 <= len(specs) <= 4 or len({s["path"] for s in specs}) != len(specs):
        raise PatchError(_INTEGRITY)
    if any(
        s["root"] != specs[0]["root"] or s["git"][:3] != specs[0]["git"][:3]
        for s in specs
    ):
        raise PatchError(_CONFLICT)
    return members


@_checked
def pin(root: str, path: str) -> str:
    """Store a canonical identity and base fingerprint, never a source snapshot."""
    names = paths(path)
    if len(names) > 1:
        bundle = _encode({"files": [pin(root, name) for name in names]})
        _group(bundle)
        read_source(bundle)
        return bundle
    with _snapshot(root, path) as (identity, *_):
        return identity


def belongs(pin: str, root: str, path: str) -> bool:
    try:
        spec = json.loads(pin)
        if "files" in spec:
            members = _group(pin)
            names = paths(path)
            return len(members) == len(names) and all(
                belongs(item, root, name)
                for item, name in zip(members, names, strict=True)
            )
        return spec["root"] == str(root) and spec["path"] == path
    except (ValueError, TypeError, KeyError, RecursionError, PatchError):
        return False


@_checked
def read_source(pin: str) -> str | list[str]:
    spec = json.loads(pin)
    if "files" in spec:
        texts = [read_source(item) for item in _group(pin)]
        if sum(len(t.encode()) for t in texts) > MAX_FILE:
            raise PatchError("整组文件原文超过 32 KiB，请缩小范围或分成多个任务。")
        return texts
    with _snapshot(spec["root"], spec["path"], pinned=pin) as (_, text, *_):
        return text


def _unique(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise PatchError(_INVALID)
    return obj


def _replace(source, edits):
    if not isinstance(edits, list) or not 1 <= len(edits) <= 12:
        raise PatchError(_INVALID)
    spans = []
    for edit in edits:
        if (
            not isinstance(edit, dict)
            or set(edit) != {"old", "new"}
            or not all(isinstance(v, str) for v in edit.values())
        ):
            raise PatchError(_INVALID)
        old, new = edit["old"], edit["new"]
        start = source.find(old)
        if not old or old == new or start < 0 or source.find(old, start + 1) != -1:
            raise PatchError(
                "提案的原文未找到、不唯一或没有变化，请提供更完整的原文后重做。"
            )
        spans.append((start, start + len(old), new))
    cursor, parts = 0, []
    for start, end, new in sorted(spans):
        if start < cursor:
            raise PatchError("提案含相互重叠的替换，请合并后重做。")
        parts.extend((source[cursor:start], new))
        cursor = end
    result = "".join([*parts, source[cursor:]])
    if result == source or len(result.encode()) > MAX_FILE or _restricted(result):
        raise PatchError("替换结果无效、超过 32 KiB 或含敏感内容，请退回重做。")
    return result


def _render(pin, source, edits, summary):
    result = _replace(source, edits)
    path = json.loads(pin)["path"]
    lines = difflib.unified_diff(
        source.splitlines(True),
        result.splitlines(True),
        fromfile="a/" + path,
        tofile="b/" + path,
    )
    diff = "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        for line in lines
    )
    if not diff or len(diff.encode()) > MAX_REPLY or _restricted(diff):
        raise PatchError("差异超过 12 KiB 或含敏感内容，请缩小修改范围后重做。")
    payload = _encode({"edits": edits, "target": _sha(result), "diff": _sha(diff)})
    return Proposal(summary, diff, _sha(_encode([pin, payload])), payload), result


@_checked
def propose(pin: str, raw: str) -> Proposal:
    if not isinstance(raw, str) or len(raw.encode()) > MAX_REPLY:
        raise PatchError("执行回执超过 12 KiB 或格式有误，请缩小修改范围后重做。")
    try:
        body = json.loads(raw, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise PatchError(_INVALID) from None
    if (
        not isinstance(body, dict)
        or set(body) != {"summary", "edits"}
        or not isinstance(body["summary"], str)
        or len(body["summary"]) > 800
        or _restricted(body["summary"])
    ):
        raise PatchError(_INVALID)
    sources = read_source(pin)
    if isinstance(sources, list):
        groups = body["edits"]
        if not isinstance(groups, list) or len(groups) != len(sources):
            raise PatchError(
                "提案必须按所选文件顺序逐一提交替换，不能缺少或增加文件。请退回重做。"
            )
        parts = [
            _render(item, source, changes, "")[0]
            for item, source, changes in zip(_group(pin), sources, groups, strict=True)
        ]
        diff = "".join(part.diff for part in parts)
        if len(diff.encode()) > MAX_REPLY or _restricted(diff):
            raise PatchError("整组差异超过 12 KiB 或含敏感内容，请拆分任务。")
        edits = _encode({"files": [part.edits for part in parts], "diff": _sha(diff)})
        return Proposal(
            body["summary"].strip(), diff, _sha(_encode([pin, edits])), edits
        )
    proposal, _ = _render(pin, sources, body["edits"], body["summary"].strip())
    return proposal


def matches(pin: str, edits: str, diff: str, digest: str) -> bool:
    try:
        if digest != _sha(_encode([pin, edits])):
            return False
        return json.loads(edits)["diff"] == _sha(diff)
    except (ValueError, TypeError, KeyError, RecursionError, AttributeError):
        return False


@_checked
def apply(pin: str, edits: str, digest: str) -> None:
    if digest != _sha(_encode([pin, edits])):
        raise PatchError(_INTEGRITY)
    spec, data = json.loads(pin), json.loads(edits)
    if "files" not in spec:
        _write(pin, data, digest)
        return
    members = _group(pin)
    if not isinstance(data["files"], list) or len(data["files"]) != len(members):
        raise PatchError(_INTEGRITY)
    jobs = []
    for item, payload in zip(members, data["files"], strict=True):
        job = (item, json.loads(payload), _sha(_encode([item, payload])))
        _write(*job, validate_only=True)
        jobs.append(job)
    # File replacement is atomic per path only. Undo only files replaced by
    # this invocation, and only while they still match our staged inode and bytes.
    undo = []
    try:
        for job in jobs:
            written = _write(*job)
            if written:
                undo.append((job, written))
        for item, part, _ in jobs:
            info = json.loads(item)
            with _snapshot(
                info["root"], info["path"], pinned=item, target=part["target"]
            ) as (_, text, *_):
                if _sha(text) != part["target"]:
                    raise PatchError(_CONFLICT)
    except Exception as exc:
        conflicts = []
        for job, written in reversed(undo):
            try:
                _write(*job, restore=written)
            except Exception:  # noqa: BLE001 - continue restoring independent files
                conflicts.append(json.loads(job[0])["path"])
        if conflicts:
            raise PatchError(
                "整组写入中止，部分文件已变化或无法回滚，请先核对 Git 差异并保留本地修改："
                + "、".join(conflicts)
            ) from exc
        raise PatchError(
            "整组写入中止，已撤回本轮已知的写入。请核对文件和 Git 差异后再试。"
        ) from exc


def _write(pin, data, digest, *, validate_only=False, restore=None):
    spec = json.loads(pin)
    root, path = spec["root"], spec["path"]
    with _snapshot(root, path, pinned=pin, target=data["target"]) as (
        _,
        source,
        directory,
        original,
        provenance,
    ):
        if restore:
            result, installed = restore
            if (
                _sha(source) != data["target"]
                or not os.path.samestat(installed, original)
                or _sha(result) != spec["base"]
            ):
                raise PatchError(_CONFLICT)
        else:
            if _sha(source) == data["target"]:
                return None  # Explicit recovery after a prior interruption.
            preview, result = _render(pin, source, data["edits"], "")
            if preview.digest != digest:
                raise PatchError(_INTEGRITY)
            if validate_only:
                return None
        temporary = ".cybersam-" + secrets.token_hex(16)
        fd = os.open(
            temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                if os.fstat(fd).st_gid != original.st_gid:
                    raise PatchError(_METADATA)
                _metadata(fd, os.fstat(fd))
                stream.write(result.encode())
                stream.flush()
                os.fchmod(fd, spec["mode"])
                os.fsync(fd)
                staged = os.fstat(fd)
            # Check again after staging to catch concurrent saves, moves and index changes.
            with _snapshot(
                root, path, pinned=pin, target=data["target"] if restore else None
            ) as (
                _,
                latest,
                current,
                st,
                current_provenance,
            ):
                if (
                    latest != source
                    or not os.path.samestat(original, st)
                    or not os.path.samestat(os.fstat(directory), os.fstat(current))
                ):
                    raise PatchError(_CONFLICT)
                candidate, info, new_provenance = _read(directory, temporary)
                if (
                    original.st_gid != info.st_gid
                    or current_provenance != provenance
                    or (provenance is not None and provenance != new_provenance)
                ):
                    raise PatchError(_METADATA)
                if (
                    candidate != result
                    or not os.path.samestat(staged, info)
                    or stat.S_IMODE(info.st_mode) != spec["mode"]
                ):
                    raise PatchError(_INTEGRITY)
                os.replace(
                    temporary,
                    Path(path).name,
                    src_dir_fd=directory,
                    dst_dir_fd=directory,
                )
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
        return source, staged

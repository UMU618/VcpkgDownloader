#!/usr/bin/env python3
"""从 %VCPKG_ROOT% 的 ports 目录分析 vcpkg 资产，并可下载到 downloads 目录。

URL 通常不是直接写在 JSON 里的，而是 portfile.cmake 的调用参数与 vcpkg.json
里的 VERSION/PORT 等变量拼出来的。例如 ports/cjson：

    vcpkg.json:     "version": "1.7.19"
    portfile.cmake: vcpkg_from_github(REPO DaveGamble/cJSON REF "v${VERSION}" ...)

=> URL:      https://github.com/DaveGamble/cJSON/archive/v1.7.19.tar.gz
   文件名:   DaveGamble-cJSON-v1.7.19.tar.gz

默认输出为 TSV：port<TAB>filename<TAB>URL（URL 取 vcpkg 使用的第一个镜像）。
--download 使用 SHA512 校验：已存在且哈希正确则跳过，不符则删除重下；下载
写入 <filename>.part，用 curl -C - 断点续传，校验通过才改名为目标文件。
--verify 只校验 downloads 中已存在的文件，不下载；缺失文件不报错。
--download 配合 --copy-from DIR 时，优先从该目录复制同名文件并校验，
  找不到或校验不通过再回退到下载。
默认只处理当前 triplet 对应的平台分支；--all-platforms 处理所有分支。

用法：
    python VcpkgDownloader.py                     # 打印所有端口的 URL
    python VcpkgDownloader.py --port cjson        # 只看 cjson
    python VcpkgDownloader.py --all-urls          # 打印 URLS 中的每个镜像
    python VcpkgDownloader.py --port cjson --download
    python VcpkgDownloader.py --download --stats  # 实际下载到 %VCPKG_ROOT%\\downloads
    python VcpkgDownloader.py --port cjson --verify
    python VcpkgDownloader.py --all-platforms --stats
    python VcpkgDownloader.py --download --copy-from D:\\cache\\vcpkg-downloads
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform as platform_mod
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

VAR_RE = re.compile(r"\$\{([^{}]+)\}")
BRACKET_OPEN_RE = re.compile(r"\[(=*)\[")
ESCAPES = {"n": "\n", "t": "\t", "r": "\r"}


class Quoted(str):
    """带引号/方括号的 CMake 参数，在 if() 中是字面量而非变量名。"""


@dataclass(frozen=True)
class Asset:
    port: str
    filename: str
    urls: Tuple[str, ...]
    sha512: str = ""


def tokenize_cmake(text: str) -> List[str]:
    """把 CMake 文本切成 token，保留括号，去掉注释，解析引号/方括号参数。"""
    tokens: List[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "#":
            while i < n and text[i] != "\n":
                i += 1
            continue

        bracket = BRACKET_OPEN_RE.match(text, i)
        if bracket:
            closer = "]" + bracket.group(1) + "]"
            start = bracket.end()
            end = text.find(closer, start)
            if end < 0:
                end = n
                i = n
            else:
                i = end + len(closer)
            tokens.append(Quoted(text[start:end]))
            continue

        if ch == '"':
            i += 1
            buf: List[str] = []
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    following = text[i + 1]
                    buf.append(ESCAPES.get(following, following))
                    i += 2
                    continue
                if c == '"':
                    i += 1
                    break
                buf.append(c)
                i += 1
            tokens.append(Quoted("".join(buf)))
            continue

        if ch in "()":
            tokens.append(ch)
            i += 1
            continue

        start = i
        while i < n and not text[i].isspace() and text[i] not in '()"#':
            i += 1
        if i == start:  # 理论上不可达，防止死循环
            i += 1
        tokens.append(text[start:i])
    return tokens


def cmake_calls(text: str) -> List[Tuple[str, List[str]]]:
    """提取顶层调用，返回 [(小写函数名, 参数 token 列表)]。"""
    tokens = tokenize_cmake(text)
    calls: List[Tuple[str, List[str]]] = []
    i = 0
    while i < len(tokens):
        name = tokens[i]
        if name in "()" or i + 1 >= len(tokens) or tokens[i + 1] != "(":
            i += 1
            continue
        depth, j, args = 1, i + 2, []
        while j < len(tokens) and depth:
            token = tokens[j]
            if token == "(":
                depth += 1
            elif token == ")":
                depth -= 1
                if depth == 0:
                    break
            args.append(token)
            j += 1
        calls.append((name.lower(), args))
        i = j + 1
    return calls


def parse_args(
    args: Sequence[str],
    single: Iterable[str] = (),
    multi: Iterable[str] = (),
    flags: Iterable[str] = (),
) -> Dict[str, object]:
    """按 cmake_parse_arguments 的规则解析参数，忽略无法识别的位置参数。"""
    singles, multis, flag_set = set(single), set(multi), set(flags)
    keywords = singles | multis
    result: Dict[str, object] = {key: None for key in singles}
    result.update({key: [] for key in multis})
    current: Optional[str] = None
    for token in args:
        if token in flag_set:
            result[token] = True
            current = None
        elif token in keywords:
            current = token
            if token in singles:
                result[token] = None
            else:
                result.setdefault(token, [])
        elif current in singles:
            result[current] = token
            current = None
        elif current in multis:
            result[current].append(token)  # type: ignore[union-attr]
    return result


def as_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return str(value[0]) if value else ""
    return str(value)


def as_list(value: object) -> List[str]:
    if isinstance(value, list):
        return [str(v) for v in value]
    text = as_text(value)
    return [text] if text else []


def expand(value: str, variables: Dict[str, str]) -> str:
    """迭代展开 ${VAR}，用轮数/长度上限防止自引用变量无限膨胀。"""
    text = value
    for _ in range(16):
        expanded = VAR_RE.sub(lambda m: variables.get(m.group(1), m.group(0)), text)
        if expanded == text:
            break
        text = expanded
        if len(text) > 8192:
            # 保留一个未解析标记，让调用方跳过这条无法可靠还原的记录。
            return text[:8192] + "${EXPAND_LIMIT}"
    return text


def version_variables(metadata: dict) -> Dict[str, str]:
    variables: Dict[str, str] = {}
    for key in ("version", "version-semver", "version-date", "version-string"):
        if key in metadata:
            variables[key.upper().replace("-", "_")] = str(metadata[key])
    # vcpkg 中 ${VERSION} 对应 vcpkg.json 里实际使用的那一种 version 字段。
    for key in ("version", "version-semver", "version-date", "version-string"):
        if key in metadata:
            variables["VERSION"] = str(metadata[key])
            break
    if "name" in metadata:
        variables["PORT"] = str(metadata["name"])
    return variables


def resolved(value: object, variables: Dict[str, str]) -> str:
    return expand(as_text(value), variables)


def normalize_sha512(value: str) -> str:
    """vcpkg 的 SHA512 为 128 位十六进制；"0" 是占位符，视为未知。"""
    text = (value or "").strip().lower()
    if "${" in text or text in ("", "0", "0" * 128):
        return ""
    if len(text) != 128 or any(c not in "0123456789abcdef" for c in text):
        return ""
    return text


def make_asset(
    port: str, filename: str, urls: Sequence[str], sha512: object = None
) -> Optional[Asset]:
    if not filename or "${" in filename:
        return None
    good_urls = tuple(dict.fromkeys(u for u in urls if u and "${" not in u))
    if not good_urls:
        return None
    return Asset(port, filename, good_urls, normalize_sha512(as_text(sha512)))


def sha512_file(path: Path) -> Optional[str]:
    digest = hashlib.sha512()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def download_asset(
    asset: Asset, downloads_dir: Path, curl: str, copy_from: Optional[Path] = None
) -> str:
    """下载单个资产，返回 skip/copied/downloaded/fail/skip_no_hash 之一。"""
    target = downloads_dir / asset.filename
    part = Path(str(target) + ".part")
    expected = normalize_sha512(asset.sha512)

    if not expected:
        print(f"SKIP\t{asset.filename}\tno usable SHA512")
        return "skip_no_hash"

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        print(f"FAIL\t{asset.filename}\tcannot create directory: {error}")
        return "fail"

    if target.is_file():
        if sha512_file(target) == expected:
            print(f"SKIP\t{asset.filename}\tSHA512 matches")
            return "skip"
        print(f"REMOVE\t{asset.filename}\tSHA512 mismatch")
        try:
            target.unlink()
        except OSError as error:
            print(f"FAIL\t{asset.filename}\tcannot remove bad file: {error}")
            return "fail"

    if copy_from is not None:
        source = copy_from / asset.filename
        if source.is_file():
            print(f"COPY\t{asset.filename}\t{source}", flush=True)
            if sha512_file(source) == expected:
                try:
                    shutil.copyfile(source, target)
                except OSError as error:
                    print(f"FAIL\t{asset.filename}\tcopy failed: {error}")
                    return "fail"
                print(f"OK\t{asset.filename}\tcopied from {source}")
                return "copied"
            print(f"WARN\t{asset.filename}\tcopy-from SHA512 mismatch, falling back to download")

    if part.is_file() and sha512_file(part) == expected:
        try:
            os.replace(part, target)
            print(f"OK\t{asset.filename}\tcomplete .part verified")
            return "downloaded"
        except OSError as error:
            print(f"FAIL\t{asset.filename}\tcannot rename .part: {error}")
            return "fail"

    reason = "no usable URL"
    for url in asset.urls:
        print(f"GET\t{asset.filename}\t{url}", flush=True)
        downloaded = False
        for attempt in range(2):
            command = [curl, "-fL", "-C", "-", "-o", str(part), url]
            try:
                result = subprocess.run(command, check=False)
            except OSError as error:
                reason = str(error)
                break
            if result.returncode == 0:
                downloaded = True
                break
            reason = f"curl exit {result.returncode}"
            if result.returncode == 33 and part.is_file() and attempt == 0:
                # 服务器不支持断点续传：删掉 .part 后仍用 -C - 从头重试一次。
                print(f"WARN\t{asset.filename}\tserver rejected resume, restarting")
                try:
                    part.unlink()
                except OSError:
                    pass
                continue
            break

        if not downloaded:
            print(f"WARN\t{asset.filename}\tdownload failed from {url}: {reason} (.part kept)")
            break

        if sha512_file(part) == expected:
            try:
                os.replace(part, target)
            except OSError as error:
                print(f"FAIL\t{asset.filename}\tcannot rename .part: {error}")
                return "fail"
            print(f"OK\t{asset.filename}\t{url}")
            return "downloaded"

        print(f"WARN\t{asset.filename}\tSHA512 mismatch from {url}, deleting .part")
        try:
            part.unlink()
        except OSError:
            pass
        reason = "SHA512 mismatch after download"

    print(f"FAIL\t{asset.filename}\t{reason}")
    return "fail"


def dedupe_assets(assets: Sequence[Asset]) -> List[Asset]:
    """同名同哈希的资产只保留一条；同名不同哈希则都保留，避免掩盖冲突。"""
    seen = set()
    unique: List[Asset] = []
    for asset in assets:
        key = (asset.filename, asset.sha512)
        if key in seen:
            continue
        seen.add(key)
        unique.append(asset)
    return unique


def download_assets(
    assets: Sequence[Asset], downloads_dir: Path, copy_from: Optional[str] = None
) -> Optional[Dict[str, int]]:
    curl = shutil.which("curl") or shutil.which("curl.exe")
    if not curl:
        print("找不到 curl，无法下载", file=sys.stderr)
        return None
    copy_dir: Optional[Path] = None
    if copy_from:
        candidate = Path(copy_from)
        if candidate.is_dir():
            copy_dir = candidate
        else:
            print(f"WARN\t--copy-from 目录无效，忽略：{candidate}", file=sys.stderr)
    counts: Dict[str, int] = {}
    for asset in dedupe_assets(assets):
        status = download_asset(asset, downloads_dir, curl, copy_dir)
        counts[status] = counts.get(status, 0) + 1
    return counts


def verify_assets(assets: Sequence[Asset], downloads_dir: Path) -> Dict[str, int]:
    """只校验 downloads 中已存在的文件；缺失或无哈希的资产不计入错误。"""
    counts: Dict[str, int] = {}
    for asset in dedupe_assets(assets):
        expected = normalize_sha512(asset.sha512)
        if not expected:
            status = "no_hash"
        else:
            target = downloads_dir / asset.filename
            if not target.is_file():
                status = "missing"
            else:
                actual = sha512_file(target)
                if actual == expected:
                    status = "ok"
                    print(f"OK\t{asset.filename}")
                else:
                    status = "mismatch"
                    print(
                        f"BAD\t{asset.filename}\texpected={expected}\t"
                        f"actual={actual or 'unreadable'}"
                    )
        counts[status] = counts.get(status, 0) + 1
    return counts


def sanitize_ref(ref: str) -> str:
    return ref.replace("/", "_-")


def split_repo(repo: str, expected_parts: int = 2) -> Optional[List[str]]:
    parts = repo.split("/")
    return parts if len(parts) == expected_parts and all(parts) else None


def assets_from_call(
    port: str, name: str, args: Sequence[str], variables: Dict[str, str]
) -> List[Asset]:
    asset: Optional[Asset] = None

    if name == "vcpkg_from_github":
        info = parse_args(
            args,
            single=("OUT_SOURCE_PATH", "REPO", "REF", "SHA512", "HEAD_REF",
                    "GITHUB_HOST", "AUTHORIZATION_TOKEN", "FILE_DISAMBIGUATOR"),
            multi=("PATCHES",),
            flags=("USE_TARBALL_API",),
        )
        repo, ref = resolved(info["REPO"], variables), resolved(info["REF"], variables)
        parts = split_repo(repo)
        if parts and ref:
            host = resolved(info["GITHUB_HOST"], variables) or "https://github.com"
            org, repo_name = parts
            if info.get("USE_TARBALL_API"):
                url = f"{host}/api/v3/repos/{org}/{repo_name}/tarball/{ref}"
            else:
                url = f"{host}/{org}/{repo_name}/archive/{ref}.tar.gz"
            disambiguator = resolved(info["FILE_DISAMBIGUATOR"], variables)
            suffix = f"-{disambiguator}" if disambiguator else ""
            filename = f"{org}-{repo_name}-{sanitize_ref(ref)}{suffix}.tar.gz"
            asset = make_asset(port, filename, [url], resolved(info["SHA512"], variables))

    elif name == "vcpkg_from_gitlab":
        info = parse_args(
            args,
            single=("GITLAB_URL", "REPO", "REF", "SHA512", "HEAD_REF",
                    "FILE_DISAMBIGUATOR", "AUTHORIZATION_TOKEN"),
            multi=("PATCHES",),
        )
        host, repo = resolved(info["GITLAB_URL"], variables), resolved(info["REPO"], variables)
        ref = resolved(info["REF"], variables)
        if host and repo and ref:
            repo_name = repo.rsplit("/", 1)[-1]
            disambiguator = resolved(info["FILE_DISAMBIGUATOR"], variables)
            suffix = f"-{disambiguator}" if disambiguator else ""
            filename = f"{repo.replace('/', '-')}-{sanitize_ref(ref)}{suffix}.tar.gz"
            url = f"{host}/{repo}/-/archive/{ref}/{repo_name}-{ref}.tar.gz"
            asset = make_asset(port, filename, [url], resolved(info["SHA512"], variables))

    elif name == "vcpkg_from_bitbucket":
        info = parse_args(
            args,
            single=("OUT_SOURCE_PATH", "REPO", "REF", "SHA512", "HEAD_REF"),
            multi=("PATCHES",),
        )
        repo, ref = resolved(info["REPO"], variables), resolved(info["REF"], variables)
        parts = split_repo(repo)
        if parts and ref:
            org, repo_name = parts
            filename = f"{org}-{repo_name}-{sanitize_ref(ref)}.tar.gz"
            url = f"https://bitbucket.com/{org}/{repo_name}/get/{ref}.tar.gz"
            asset = make_asset(port, filename, [url], resolved(info["SHA512"], variables))

    elif name in ("vcpkg_from_sourceforge", "vcpkg_download_sourceforge"):
        info = parse_args(
            args,
            single=("OUT_SOURCE_PATH", "REPO", "REF", "SHA512", "FILENAME", "WORKING_DIRECTORY"),
            flags=("DISABLE_SSL", "NO_REMOVE_ONE_LEVEL"),
        )
        repo, ref = resolved(info["REPO"], variables), resolved(info["REF"], variables)
        filename = resolved(info["FILENAME"], variables)
        parts = split_repo(repo, expected_parts=1) or split_repo(repo, expected_parts=2)
        if parts and filename:
            org, sub = parts[0], (parts[1] if len(parts) == 2 else "")
            if ref:
                url = f"https://sourceforge.net/projects/{org}/files/{sub}/{ref}/{filename}/download"
            else:
                url = f"https://sourceforge.net/projects/{repo}/files/{filename}/download"
            asset = make_asset(port, filename, [url], resolved(info["SHA512"], variables))

    elif name == "vcpkg_download_distfile":
        info = parse_args(
            args,
            single=("FILENAME", "SHA512"),
            multi=("URLS", "HEADERS"),
            flags=("SKIP_SHA512", "SILENT_EXIT", "QUIET", "ALWAYS_REDOWNLOAD"),
        )
        asset = make_asset(
            port,
            resolved(info["FILENAME"], variables),
            [expand(u, variables) for u in as_list(info["URLS"])],
            resolved(info["SHA512"], variables),
        )

    return [asset] if asset else []


FALSE_CONSTANTS = {"", "0", "OFF", "NO", "FALSE", "N", "IGNORE", "NOTFOUND"}
COMPARISONS = {
    "STREQUAL", "EQUAL", "MATCHES", "IN_LIST", "LESS", "GREATER", "STRLESS", "STRGREATER"
}


def normalize_arch(arch: str) -> str:
    value = (arch or "").lower()
    return {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64"}.get(value, value)


def current_platform_variables() -> Dict[str, str]:
    """根据 VCPKG_DEFAULT_TRIPLET / 主机系统生成 vcpkg 的条件变量。"""
    host = platform_mod.system()
    host_windows, host_darwin, host_linux = host == "Windows", host == "Darwin", host == "Linux"
    machine = normalize_arch(platform_mod.machine())
    triplet = (os.environ.get("VCPKG_DEFAULT_TRIPLET")
               or os.environ.get("VCPKG_DEFAULT_HOST_TRIPLET") or "")
    if not triplet:
        if host_windows:
            triplet = f"{machine}-windows"
        elif host_darwin:
            triplet = f"{machine}-osx"
        else:
            triplet = f"{machine}-linux"
    parts = triplet.split("-")
    arch = normalize_arch(parts[0]) if parts else machine
    words = {part.lower() for part in parts[1:]}
    is_windows = "windows" in words or "uwp" in words
    is_linux, is_android = "linux" in words, "android" in words
    is_ios, is_freebsd = "ios" in words, "freebsd" in words
    is_osx = "osx" in words or "darwin" in words or "macos" in words
    cmake_system = ""
    if is_linux:
        cmake_system = "Linux"
    elif is_osx:
        cmake_system = "Darwin"
    elif is_android:
        cmake_system = "Android"
    elif is_ios:
        cmake_system = "iOS"
    elif is_freebsd:
        cmake_system = "FreeBSD"

    def flag(value: bool) -> str:
        return "1" if value else ""

    return {
        "VCPKG_DEFAULT_TRIPLET": triplet,
        "VCPKG_TARGET_TRIPLET": triplet,
        "VCPKG_TARGET_ARCHITECTURE": arch,
        "VCPKG_TARGET_IS_WINDOWS": flag(is_windows),
        "VCPKG_TARGET_IS_UWP": flag("uwp" in words),
        "VCPKG_TARGET_IS_LINUX": flag(is_linux),
        "VCPKG_TARGET_IS_OSX": flag(is_osx),
        "VCPKG_TARGET_IS_DARWIN": flag(is_osx),
        "VCPKG_TARGET_IS_ANDROID": flag(is_android),
        "VCPKG_TARGET_IS_IOS": flag(is_ios),
        "VCPKG_TARGET_IS_FREEBSD": flag(is_freebsd),
        "VCPKG_CMAKE_SYSTEM_NAME": cmake_system,
        "CMAKE_SYSTEM_NAME": "Windows" if is_windows else (cmake_system or "Windows"),
        "CMAKE_HOST_SYSTEM_NAME": host,
        "CMAKE_HOST_WIN32": flag(host_windows),
        "VCPKG_HOST_IS_WINDOWS": flag(host_windows),
        "VCPKG_HOST_IS_LINUX": flag(host_linux),
        "VCPKG_HOST_IS_OSX": flag(host_darwin),
        "WIN32": flag(host_windows),
        "MSVC": flag(host_windows),
        "APPLE": flag(host_darwin or is_osx),
        "UNIX": flag(host_linux or host_darwin or is_linux or is_osx),
        "VCPKG_LIBRARY_LINKAGE": "static" if "static" in words else "dynamic",
        "VCPKG_USE_HEAD_VERSION": "",
        "VCPKG_BUILD_TYPE": "",
    }


def cmake_truthy(value: str) -> bool:
    text = (value or "").strip().upper()
    return text not in FALSE_CONSTANTS and not text.endswith("-NOTFOUND")


def split_condition(tokens: Sequence[str], operator: str) -> List[List[str]]:
    parts: List[List[str]] = []
    current: List[str] = []
    depth = 0
    for token in tokens:
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
        if depth == 0 and token == operator:
            parts.append(current)
            current = []
        else:
            current.append(token)
    parts.append(current)
    return parts


def has_full_parens(tokens: Sequence[str]) -> bool:
    if not tokens or tokens[0] != "(":
        return False
    depth = 0
    for index, token in enumerate(tokens):
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
            if depth == 0:
                return index == len(tokens) - 1
    return False


def eval_condition_or(tokens: Sequence[str], variables: Dict[str, str]) -> bool:
    return any(eval_condition_and(part, variables) for part in split_condition(tokens, "OR"))


def eval_condition_and(tokens: Sequence[str], variables: Dict[str, str]) -> bool:
    return all(eval_condition_not(part, variables) for part in split_condition(tokens, "AND"))


def eval_condition_not(tokens: Sequence[str], variables: Dict[str, str]) -> bool:
    if tokens and tokens[0] == "NOT":
        return not eval_condition_not(tokens[1:], variables)
    return eval_condition_atom(tokens, variables)


def condition_value(token: str, variables: Dict[str, str]) -> str:
    """CMake 的 if() 会把裸 token 当变量名取值，而不仅是展开 ${VAR}。"""
    if isinstance(token, Quoted):
        return expand(str(token), variables)
    if token in ("NOT", "AND", "OR", "DEFINED") or token in COMPARISONS:
        return token
    if "${" in token:
        return expand(token, variables)
    return variables.get(token, "")


def eval_condition_atom(tokens: Sequence[str], variables: Dict[str, str]) -> bool:
    if not tokens:
        return False
    if has_full_parens(tokens):
        return eval_condition_or(tokens[1:-1], variables)
    if tokens[0] == "DEFINED":
        if len(tokens) <= 1:
            return False
        name = str(tokens[1])
        if name.startswith("ENV{") and name.endswith("}"):
            return name[4:-1] in os.environ
        return name in variables
    values = [condition_value(token, variables) for token in tokens]
    if len(values) >= 3 and values[1] in COMPARISONS:
        left, operator, right = values[0], values[1], values[2]
        if operator == "STREQUAL":
            return left == right
        if operator == "MATCHES":
            return re.search(right, left) is not None
        if operator == "IN_LIST":
            return left in variables.get(right, "").split(";")
        if operator in ("STRLESS", "STRGREATER"):
            return left < right if operator == "STRLESS" else left > right
        try:
            a, b = int(left), int(right)
        except ValueError:
            return False
        if operator == "EQUAL":
            return a == b
        if operator == "LESS":
            return a < b
        return a > b
    return cmake_truthy(values[0])


def branch_active(stack: Sequence[Dict[str, bool]]) -> bool:
    return all(frame["active"] for frame in stack)


def apply_set(args: Sequence[str], variables: Dict[str, str]) -> None:
    if len(args) < 2:
        return
    values = list(args[1:])
    if "CACHE" in values:
        values = values[: values.index("CACHE")]
    if values and values[-1] == "PARENT_SCOPE":
        values.pop()
    variables[args[0]] = ";".join(expand(value, variables) for value in values)


def collect_assets(
    root: Path, wanted: Optional[set] = None, all_platforms: bool = False
) -> Tuple[List[Asset], Dict[str, object]]:
    assets: List[Asset] = []
    platform_vars = {} if all_platforms else current_platform_variables()
    stats: Dict[str, object] = {
        "ports": 0,
        "portfiles": 0,
        "triplet": platform_vars.get("VCPKG_TARGET_TRIPLET", "all"),
    }
    ports_dir = root / "ports"
    for portfile in sorted(ports_dir.glob("*/portfile.cmake")):
        port_dir = portfile.parent
        metadata_path = port_dir / "vcpkg.json"
        metadata: dict = {}
        if metadata_path.is_file():
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError):
                pass
        port = str(metadata.get("name") or port_dir.name)
        if wanted and port not in wanted and port_dir.name not in wanted:
            continue
        stats["portfiles"] = int(stats["portfiles"]) + 1
        stats["ports"] = int(stats["ports"]) + 1
        variables: Dict[str, str] = dict(platform_vars)
        variables.update(version_variables(metadata))
        variables.setdefault("PORT", port_dir.name)
        calls = cmake_calls(portfile.read_text(encoding="utf-8-sig", errors="replace"))
        cond_stack: List[Dict[str, bool]] = []
        for call_name, args in calls:
            if call_name == "if":
                parent = branch_active(cond_stack)
                if all_platforms:
                    active, taken = True, False
                else:
                    active = parent and eval_condition_or(args, variables)
                    taken = active
                cond_stack.append({"parent": parent, "active": active, "taken": taken})
                continue
            if call_name in ("elseif", "else"):
                if not cond_stack:
                    continue
                frame = cond_stack[-1]
                if all_platforms:
                    frame["active"] = frame["parent"]
                    frame["taken"] = False
                else:
                    active = frame["parent"] and not frame["taken"] and (
                        call_name == "else" or eval_condition_or(args, variables)
                    )
                    frame["active"] = active
                    frame["taken"] = frame["taken"] or active
                continue
            if call_name == "endif":
                if cond_stack:
                    cond_stack.pop()
                continue
            if not branch_active(cond_stack):
                continue
            if call_name == "set":
                apply_set(args, variables)
            elif call_name == "unset":
                if args:
                    variables.pop(args[0], None)
            else:
                assets.extend(assets_from_call(port, call_name, args, variables))
    return assets, stats


def main(argv: Optional[Sequence[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=os.environ.get("VCPKG_ROOT"),
                        help="vcpkg 根目录，默认取环境变量 VCPKG_ROOT")
    parser.add_argument("--port", action="append", default=[],
                        help="只输出指定端口（可重复），例如 --port cjson")
    parser.add_argument("--all-urls", action="store_true",
                        help="URLS 有多个镜像时全部输出，默认只输出第一个")
    parser.add_argument("--all-platforms", action="store_true",
                        help="处理所有平台分支，默认只处理当前 triplet")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--download", action="store_true",
                      help="实际下载到 %%VCPKG_ROOT%%\\downloads，并按 SHA512 校验")
    mode.add_argument("--verify", action="store_true",
                      help="只校验 downloads 中已存在的文件，不下载")
    parser.add_argument("--copy-from", metavar="DIR",
                        help="--download 时优先从该目录复制同名文件，找不到再下载")
    parser.add_argument("--stats", action="store_true", help="在 stderr 输出统计信息")
    args = parser.parse_args(argv)

    if not args.root:
        parser.error("未设置 VCPKG_ROOT，请用 --root 指定 vcpkg 根目录")
    root = Path(args.root)
    if not (root / "ports").is_dir():
        parser.error(f"找不到 ports 目录：{root / 'ports'}")
    if args.copy_from and not args.download:
        print("WARN\t--copy-from 只在 --download 时生效，已忽略", file=sys.stderr)

    wanted = set(args.port)
    assets, stats = collect_assets(root, wanted or None, args.all_platforms)

    if args.download:
        counts = download_assets(assets, root / "downloads", args.copy_from)
        if counts is None:
            return 2
        if args.stats:
            detail = " ".join(f"{key}={value}" for key, value in sorted(counts.items()))
            unique = len(dedupe_assets(assets))
            print(f"ports={stats['ports']} triplet={stats['triplet']} assets={len(assets)} unique={unique} {detail}", file=sys.stderr)
        return 1 if counts.get("fail", 0) else 0

    if args.verify:
        counts = verify_assets(assets, root / "downloads")
        if args.stats:
            detail = " ".join(f"{key}={value}" for key, value in sorted(counts.items()))
            unique = len(dedupe_assets(assets))
            print(f"ports={stats['ports']} triplet={stats['triplet']} assets={len(assets)} unique={unique} {detail}", file=sys.stderr)
        return 1 if counts.get("mismatch", 0) else 0

    printed = 0
    for asset in assets:
        if wanted and asset.port not in wanted:
            continue
        for url in asset.urls if args.all_urls else asset.urls[:1]:
            print(f"{asset.port}\t{asset.filename}\t{url}")
            printed += 1

    if args.stats:
        print(
            f"ports={stats['ports']} triplet={stats['triplet']} "
            f"assets={len(assets)} printed={printed}",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

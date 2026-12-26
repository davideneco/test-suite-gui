# -*- coding: utf-8 -*-
"""Gestion unifiée des ressources, de l'environnement d'exécution et du mode fichier unique (.pyz).

Fonctionne de manière transparente :
- depuis un dépôt source classique (aucune copie, chemins directs) ;
- depuis un exécutable unique auto-extractible Python (`zipapp` / `.pyz`, ex. `dist/BenchSuite-v1.0.50`).

Dans le mode fichier unique, les fichiers qui doivent impérativement exister sur le disque
(sources C compilées par `gcc`, `suites/*.json`, icône SVG, `core/priv_helper.py` exécuté par
`pkexec`/`sudo`) sont extraits de façon atomique et idempotente dans un dossier privé utilisateur
`~/.cache/benchsuite/bundle-<empreinte>/` (`0o700`).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import zipfile
import zipimport
from typing import Optional

_BUILD_INFO_MEMBER = "_benchsuite_build.json"
_ARCHIVE_CACHE: Optional[str] = None
_ARCHIVE_CHECKED = False
_BUNDLE_DIR_CACHE: Optional[str] = None
_ARCHIVE_SHA_CACHE: Optional[str] = None


def _normalize_rel_parts(parts: tuple) -> str:
    rel = "/".join(str(p).strip("/\\") for p in parts if str(p).strip("/\\"))
    if not rel:
        return ""
    norm = os.path.normpath(rel).replace("\\", "/")
    if norm.startswith("..") or norm.startswith("/") or "/../" in norm:
        raise ValueError(f"Chemin de ressource non autorisé : {rel!r}")
    return norm


def get_bundle_archive() -> Optional[str]:
    """Retourne le chemin absolu de l'archive zipapp courante, ou None en exécution dépôt."""
    global _ARCHIVE_CACHE, _ARCHIVE_CHECKED
    if _ARCHIVE_CHECKED:
        return _ARCHIVE_CACHE

    candidates = []
    # 1. Chargeur zipimport de ce module (source la plus fiable)
    loader = globals().get("__loader__")
    if isinstance(loader, zipimport.zipimporter) and getattr(loader, "archive", None):
        candidates.append(str(loader.archive))

    # 2. __file__ de ce module : <archive>/core/resources.py
    here = os.path.abspath(__file__)
    maybe_root = os.path.dirname(os.path.dirname(here))
    candidates.append(maybe_root)

    # 3. Point d'entrée argv[0]
    if sys.argv and sys.argv[0]:
        candidates.append(os.path.abspath(sys.argv[0]))

    found: Optional[str] = None
    for cand in candidates:
        if cand and os.path.isfile(cand) and zipfile.is_zipfile(cand):
            found = os.path.realpath(cand)
            break

    _ARCHIVE_CACHE = found
    _ARCHIVE_CHECKED = True
    return found


def is_bundled() -> bool:
    """Retourne True si BenchSuite s'exécute depuis un fichier unique (.pyz / zipapp)."""
    return get_bundle_archive() is not None


def get_executable_path() -> Optional[str]:
    """Retourne le chemin du fichier exécutable unique si packagé, sinon None."""
    return get_bundle_archive()


def get_repo_root() -> str:
    """Racine du dépôt source (ou chemin de l'archive si packagé)."""
    arch = get_bundle_archive()
    if arch:
        return arch
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_python_import_root() -> str:
    """Chemin utilisable dans `sys.path` par un sous-processus Python (dépôt ou archive `.pyz`)."""
    return get_repo_root()


def get_system_python() -> str:
    """Retourne un interpréteur `python3` système fiable (même si l'appelant est packagé)."""
    exe = sys.executable or ""
    base = os.path.basename(exe).lower()
    if exe and os.path.isfile(exe) and os.access(exe, os.X_OK) and base.startswith("python"):
        return exe
    for name in ("python3", "python"):
        found = shutil.which(name)
        if found:
            return found
    return "python3"


def _archive_fingerprint(archive_path: str) -> str:
    """Empreinte courte SHA-256 de l'archive (mémorisée)."""
    global _ARCHIVE_SHA_CACHE
    if _ARCHIVE_SHA_CACHE is not None:
        return _ARCHIVE_SHA_CACHE
    h = hashlib.sha256()
    with open(archive_path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    _ARCHIVE_SHA_CACHE = h.hexdigest()[:12]
    return _ARCHIVE_SHA_CACHE


def _safe_mkdir_private(path: str) -> bool:
    """Crée un répertoire appartenant à l'utilisateur courant (mode 0o700, sans symlink)."""
    try:
        if os.path.islink(path):
            return False
        os.makedirs(path, mode=0o700, exist_ok=True)
        st = os.lstat(path)
        if not os.path.isdir(path) or os.path.islink(path):
            return False
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return False
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
        return True
    except OSError:
        return False


def get_cache_root() -> str:
    """Retourne `~/.cache/benchsuite` (ou `$XDG_CACHE_HOME/benchsuite`)."""
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "benchsuite")


def _cleanup_old_bundles(cache_root: str, keep_name: str) -> None:
    """Supprime en best-effort les anciens répertoires `bundle-*` (hors version active)."""
    try:
        if not os.path.isdir(cache_root) or os.path.islink(cache_root):
            return
        for entry in os.listdir(cache_root):
            if not entry.startswith("bundle-") or entry == keep_name:
                continue
            full = os.path.join(cache_root, entry)
            if os.path.islink(full) or not os.path.isdir(full):
                continue
            try:
                st = os.lstat(full)
                if hasattr(os, "getuid") and st.st_uid != os.getuid():
                    continue
                shutil.rmtree(full, ignore_errors=True)
            except OSError:
                pass
    except OSError:
        pass


def get_bundle_extract_dir() -> str:
    """Retourne le dossier privé d'extraction des ressources du fichier unique courant."""
    global _BUNDLE_DIR_CACHE
    arch = get_bundle_archive()
    if not arch:
        return get_repo_root()
    if _BUNDLE_DIR_CACHE and os.path.isdir(_BUNDLE_DIR_CACHE) and not os.path.islink(_BUNDLE_DIR_CACHE):
        return _BUNDLE_DIR_CACHE

    fp = _archive_fingerprint(arch)
    cache_root = get_cache_root()
    bundle_name = f"bundle-{fp}"
    target = os.path.join(cache_root, bundle_name)

    if _safe_mkdir_private(cache_root) and _safe_mkdir_private(target):
        _cleanup_old_bundles(cache_root, bundle_name)
        _BUNDLE_DIR_CACHE = target
        return target

    # Repli privé dans /tmp si ~/.cache est en lecture seule ou compromis
    fallback = tempfile.mkdtemp(prefix=f"benchsuite-{bundle_name}-")
    try:
        os.chmod(fallback, 0o700)
    except OSError:
        pass
    _BUNDLE_DIR_CACHE = fallback
    return fallback


def _atomic_write_bytes(dst: str, data: bytes, mode: int = 0o600) -> None:
    parent = os.path.dirname(dst)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".bs-res-", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, dst)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _extract_member(zf: zipfile.ZipFile, member: str, dest_root: str) -> str:
    clean = _normalize_rel_parts((member,))
    dst = os.path.join(dest_root, clean)
    if os.path.isfile(dst) and not os.path.islink(dst):
        info = zf.getinfo(member)
        try:
            if os.path.getsize(dst) == info.file_size:
                return dst
        except OSError:
            pass
    mode = 0o600 if clean.endswith("priv_helper.py") else 0o644
    _atomic_write_bytes(dst, zf.read(member), mode=mode)
    return dst


def get_resource_path(*parts: str, materialize: bool = True) -> str:
    """Retourne un chemin fichier/dossier réel utilisable par l'OS et les outils externes.

    - En mode dépôt : retourne `<racine>/<parts>` sans rien copier.
    - En mode `.pyz` : extrait le fichier ou le sous-dossier dans le cache privé si `materialize=True`.
    """
    rel = _normalize_rel_parts(parts)
    arch = get_bundle_archive()
    if not arch:
        return os.path.join(get_repo_root(), *rel.split("/")) if rel else get_repo_root()

    dest_root = get_bundle_extract_dir()
    target = os.path.join(dest_root, *rel.split("/")) if rel else dest_root
    if not materialize:
        return target

    try:
        with zipfile.ZipFile(arch, "r") as zf:
            names = zf.namelist()
            if rel in names:
                return _extract_member(zf, rel, dest_root)
            prefix = rel.rstrip("/") + "/"
            matched = [n for n in names if n.startswith(prefix) and not n.endswith("/")]
            if matched:
                os.makedirs(target, mode=0o700, exist_ok=True)
                for member in matched:
                    _extract_member(zf, member, dest_root)
                return target
    except Exception:
        pass
    return target


def read_resource_bytes(*parts: str) -> Optional[bytes]:
    """Lit une ressource en mémoire (directement depuis le `.pyz` sans extraction disque)."""
    rel = _normalize_rel_parts(parts)
    if not rel:
        return None
    arch = get_bundle_archive()
    if not arch:
        fpath = os.path.join(get_repo_root(), *rel.split("/"))
        if not os.path.isfile(fpath):
            return None
        try:
            with open(fpath, "rb") as f:
                return f.read()
        except OSError:
            return None
    try:
        with zipfile.ZipFile(arch, "r") as zf:
            if rel in zf.namelist():
                return zf.read(rel)
    except Exception:
        pass
    return None


def read_resource_text(*parts: str, encoding: str = "utf-8") -> str:
    """Lit une ressource texte en mémoire (chaîne vide si absente/illisible)."""
    raw = read_resource_bytes(*parts)
    if raw is None:
        return ""
    try:
        return raw.decode(encoding, errors="replace")
    except Exception:
        return ""


def read_build_info() -> dict:
    """Lit les métadonnées embarquées (`version`, `commit`, `built_at`) d'un exécutable unique."""
    txt = read_resource_text(_BUILD_INFO_MEMBER)
    if not txt:
        return {}
    try:
        data = json.loads(txt)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_log_path() -> str:
    """Chemin du journal graphique de BenchSuite (`~/.cache/benchsuite/benchsuite.log`)."""
    return os.path.join(get_cache_root(), "benchsuite.log")


def open_rotating_log(max_bytes: int = 2 * 1024 * 1024) -> Optional[object]:
    """Ouvre le fichier journal en mode ajout avec rotation simple (`.log.1`)."""
    cache_root = get_cache_root()
    if not _safe_mkdir_private(cache_root):
        return None
    log_path = get_log_path()
    try:
        if os.path.isfile(log_path) and os.path.getsize(log_path) > max_bytes:
            bak = log_path + ".1"
            try:
                os.replace(log_path, bak)
            except OSError:
                pass
        fh = open(log_path, "a", encoding="utf-8", buffering=1)
        try:
            os.chmod(log_path, 0o600)
        except OSError:
            pass
        return fh
    except OSError:
        return None

"""Process-local risk evidence; never reused to authorize a merge."""

from fnmatch import fnmatchcase

from .projects import default_project, resolve_projects

DEFAULT_PATHS = ("**/auth/**", "**/*secret*", "**/*billing*", "**/migrations/**", "**/*migration*")
ACTION = "high-risk: human merge"
_holds: dict[tuple[str, str], tuple[tuple[str, ...], str]] = {}


def settings(cfg: dict, feature: dict, project: dict | None = None) -> tuple[bool, tuple[str, ...]]:
    if project is None:
        projects = resolve_projects(cfg)
        default = default_project(cfg)
        project = projects.get(str(feature.get("project") or default)) or projects.get(default) or {}
    # Synthesized flat entries are snapshots; live top-level values take precedence.
    effective = dict(cfg)
    if not project.get("implicit"):
        effective.update({key: project[key] for key in ("risk_hold", "risk_paths") if key in project})
    from .store import knob_bool

    enabled = knob_bool(effective, "risk_hold", False, strict=False)
    paths = effective.get("risk_paths", DEFAULT_PATHS)
    if not isinstance(paths, (list, tuple)) or not all(isinstance(p, str) for p in paths):
        paths = DEFAULT_PATHS
    return enabled, tuple(paths)


def reason(body: str, files: list[dict], paths: tuple[str, ...]) -> str:
    from .loop._common import summary_fields

    if summary_fields(body).get("door") == "one-way":
        return "Door: one-way"
    for file in files:
        path = file["path"]
        if file["changeType"] == "DELETED":
            return f"deleted file: {path}"
        for pattern in paths:
            # **/ also matches zero directories, including root-level auth/ and secrets.
            if fnmatchcase(path, pattern) or (pattern.startswith("**/") and fnmatchcase(path, pattern[3:])):
                return f"sensitive path: {path} (matches {pattern})"
    return ""


def record(feature: dict, pr_url: str, paths: tuple[str, ...], why: str) -> None:
    key = (str(feature["id"]), pr_url)
    if why:
        _holds[key] = (paths, why)
    else:
        _holds.pop(key, None)


def evidence(feature: dict, paths: tuple[str, ...]) -> str:
    held = _holds.get((str(feature.get("id") or ""), str(feature.get("pr_url") or "")))
    return held[1] if held and held[0] == paths else ""

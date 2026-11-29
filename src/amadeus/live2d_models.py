"""Read-only Live2D catalog and application-owned configuration.

Only resources named by a model descriptor or standard animation discovery are
served. Model authors' files are never modified, copied or deleted.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import struct
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .config import Settings

EVENTS = frozenset({"idle", "thinking", "speaking", "happy", "shy", "angry", "confused", "dazed",
                    "head", "cheek", "shoulder", "chest", "hand"})
MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_FILES = 20000


class Live2DError(ValueError):
    def __init__(self, message: str, code: str = "live2d_invalid", status: int = 400):
        super().__init__(message)
        self.code, self.status = code, status


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Transform(_Input):
    x: float = Field(default=0, ge=-3, le=3)
    y: float = Field(default=0, ge=-3, le=3)
    scale: float = Field(default=1, ge=0.1, le=5)


class Effect(_Input):
    enabled: bool = True
    parameters: list[str] = Field(default_factory=list, max_length=100)


class Mapping(_Input):
    motion: str | None = Field(default=None, max_length=200)
    expression: str | None = Field(default=None, max_length=200)
    loop: bool = False
    priority: int = Field(default=2, ge=1, le=3)
    fade_in: float = Field(default=0.3, ge=0, le=30)
    fade_out: float = Field(default=0.3, ge=0, le=30)
    sound: bool = False


class TouchRegion(_Input):
    event: str = Field(max_length=80)
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)
    width: float = Field(gt=0, le=1)
    height: float = Field(gt=0, le=1)
    enabled: bool = True


class Idle(_Input):
    enabled: bool = Field(default=True, strict=True)
    breath: bool = Field(default=True, strict=True)
    sway: bool = Field(default=True, strict=True)
    strength: float = Field(default=1, ge=0, le=2)
    prefer_native: bool = Field(default=True, strict=True)


class Rendering(_Input):
    antialias: Literal["off", "standard", "high"] = "standard"


class ModelConfig(_Input):
    transform: Transform = Field(default_factory=Transform)
    mappings: dict[str, Mapping] = Field(default_factory=dict)
    eye_blink: Effect = Field(default_factory=Effect)
    lip_sync: Effect = Field(default_factory=Effect)
    touch_regions: list[TouchRegion] = Field(default_factory=list, max_length=40)
    hit_areas: dict[str, str | None] = Field(default_factory=dict)
    idle: Idle = Field(default_factory=Idle)
    rendering: Rendering = Field(default_factory=Rendering)


def _migrate_legacy_idle(config: Any) -> Any:
    """Older UI versions created empty idle mappings merely by visiting settings.

    A new idle configuration marks an intentional choice; leave its empty mapping
    intact. Migration changes the application copy, never the author's files or
    saved configuration until the user next saves settings.
    """
    result = copy.deepcopy(config)
    if not isinstance(result, dict) or "idle" in result:
        return result
    mappings = result.get("mappings")
    mapping = mappings.get("idle") if isinstance(mappings, dict) else None
    if (isinstance(mappings, dict) and isinstance(mapping, dict) and mapping.get("motion") in (None, "")
            and mapping.get("expression") in (None, "")):
        mappings.pop("idle")
    return result


def _nonfinite_json(value: str):
    raise ValueError("Non-finite values are not valid JSON")


def _json(path: Path) -> dict[str, Any]:
    try:
        if path.stat().st_size > MAX_JSON_BYTES:
            raise Live2DError(f"JSON 文件超过 8 MiB 限制：{path.name}")
        value = json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=_nonfinite_json)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (OSError, UnicodeError, ValueError) as exc:
        if isinstance(exc, Live2DError):
            raise
        raise Live2DError(f"无法读取或解析模型 JSON：{path.name}") from None


def _relative(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 2048:
        raise Live2DError("模型资源路径为空或过长。")
    parsed = PurePosixPath(value)
    if (parsed.is_absolute() or any(part in {"..", "."} for part in value.split("/"))
            or any(char in value for char in ("\\", ":", "\x00", "?"))):
        raise Live2DError("模型资源路径必须位于该模型目录内。", "live2d_path_invalid")
    return parsed.as_posix()


def _inside(root: Path, relative: str, *, exists: bool = True) -> Path:
    target = root.joinpath(*PurePosixPath(_relative(relative)).parts).resolve()
    if not target.is_relative_to(root.resolve()):
        raise Live2DError("资源符号链接指向模型目录外。", "live2d_path_invalid", 403)
    if exists and not target.is_file():
        raise Live2DError(f"模型资源不存在：{relative}", "live2d_asset_missing", 404)
    return target


def _walk(root: Path):
    count = 0
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(name for name in dirs if not (Path(directory) / name).is_symlink()
                         and (Path(directory) / name).resolve().is_relative_to(root.resolve()))
        for name in sorted(files):
            path = Path(directory) / name
            count += 1
            if count > MAX_FILES:
                raise Live2DError("模型目录包含超过 20000 个文件，请选择更具体的模型目录。")
            if not path.is_symlink() and path.resolve().is_relative_to(root.resolve()):
                yield path


def _file_id(kind: str, relative: str) -> str:
    return f"{kind}-" + hashlib.sha256(relative.encode("utf-8")).hexdigest()[:20]


def _physics_binding(root: Path, descriptor_name: str, moc: str, declared: Any,
                     candidates: list[str]) -> dict[str, Any]:
    """Resolve and inspect an existing physics export without changing its author files."""
    binding: dict[str, Any] = {"file": None, "url": None, "declared_file": declared if isinstance(declared, str) else None,
                               "source": None, "status": "unavailable", "candidates": candidates,
                               "settings": 0, "inputs": [], "outputs": [], "errors": []}
    selected = None
    if declared:
        try:
            relative = _relative(declared)
            if not relative.lower().endswith(".physics3.json"):
                raise Live2DError("声明的物理资源不是 .physics3.json 文件。")
            _inside(root, relative)
            selected = relative
            binding["source"] = "declared"
        except Live2DError as exc:
            binding["errors"].append(str(exc))
            if exc.code != "live2d_asset_missing":
                binding["status"] = "invalid"
                return binding
            binding["status"] = "missing"
    if selected is None:
        stems = {descriptor_name.removesuffix(".model3.json").casefold(),
                 PurePosixPath(moc).name.removesuffix(".moc3").casefold()}
        preferred = [relative for relative in candidates
                     if PurePosixPath(relative).name.removesuffix(".physics3.json").casefold() in stems]
        choices = preferred or candidates
        if len(choices) == 1:
            selected = choices[0]
            binding["source"] = "same_stem" if preferred else "unique"
        elif len(choices) > 1:
            binding["status"] = "ambiguous"
            binding["errors"].append("发现多个可能的 physics3 文件，无法安全确定对应物理；请在模型清单中明确指定。")
            return binding
        else:
            if not declared:
                binding["errors"].append("模型目录未包含可绑定的 .physics3.json，保持无物理展示。")
            return binding
    try:
        document = _json(_inside(root, selected))
        settings = document.get("PhysicsSettings")
        if document.get("Version") != 3 or not isinstance(settings, list):
            raise Live2DError(f"物理文件不是标准 Cubism physics3 格式：{selected}")
        inputs: set[str] = set()
        outputs: set[str] = set()
        for setting in settings:
            if not isinstance(setting, dict) or any(not isinstance(setting.get(key), list) for key in ("Input", "Output", "Vertices")):
                raise Live2DError(f"物理文件的输入、输出或粒子结构无效：{selected}")
            for entries, key, target in ((setting["Input"], "Source", inputs), (setting["Output"], "Destination", outputs)):
                for entry in entries:
                    parameter = entry.get(key) if isinstance(entry, dict) else None
                    if (not isinstance(parameter, dict) or parameter.get("Target") != "Parameter"
                            or not isinstance(parameter.get("Id"), str) or not parameter["Id"]):
                        raise Live2DError(f"物理文件包含无效参数引用：{selected}")
                    target.add(parameter["Id"])
        binding.update(file=selected, status="bound", settings=len(settings), inputs=sorted(inputs), outputs=sorted(outputs))
        if not settings:
            binding["errors"].append("物理文件未配置 PhysicsSettings，不会产生物理效果。")
    except Live2DError as exc:
        binding["status"] = "invalid"
        binding["errors"].append(str(exc))
    return binding


def _idle_motion(motions: list[dict[str, Any]]) -> str | None:
    """Only explicit Idle names qualify; touch_idle and unrelated scenes do not."""
    pattern = re.compile(r"(?:idle|待机|待機)(?:[\s_-]?(\d{1,6}))?", re.IGNORECASE)
    candidates = []
    for motion in motions:
        if motion.get("validation", {}).get("errors"):
            continue
        group = pattern.fullmatch(str(motion.get("group", "")))
        name = pattern.fullmatch(str(motion.get("name", "")))
        if not group and not name:
            continue
        match = group or name
        assert match is not None
        number = int(match.group(1)) if match.group(1) else 0
        candidates.append(((number, 0 if group else 1, motion.get("index", 0), motion["file"]), motion["id"]))
    return min(candidates, default=(None, None), key=lambda item: item[0])[1]


class Live2DModels:
    def __init__(self, settings: Settings, *, builtin_root: Path | None = None):
        self.project = settings.root.resolve()
        self.cubism_root = self.project / "art/cubism"
        self.builtin = builtin_root or Path(__file__).parent / "web/assets"
        self.storage = settings.path(settings.runtime_dir) / "live2d.json"
        self.lock = threading.RLock()
        self.records: dict[str, dict[str, Any]] = {}
        self.state: dict[str, Any] = {"enabled": True, "selected_model": "builtin-kurisu-neutral", "models": {}}
        self.imports: list[dict[str, Any]] = []
        self.catalog_warnings: list[str] = []
        self.load_error: str | None = None
        if self.storage.is_file():
            try:
                saved = _json(self.storage)
                state = saved.get("settings")
                imports = saved.get("imports")
                if (not isinstance(state, dict) or not isinstance(imports, list)
                        or not isinstance(state.get("enabled"), bool)
                        or not isinstance(state.get("selected_model"), str)
                        or not isinstance(state.get("models"), dict)
                        or set(state) - {"enabled", "selected_model", "models"}
                        or any(not isinstance(item, dict) or not isinstance(item.get("path"), str)
                               or item.get("descriptor") is not None and not isinstance(item["descriptor"], dict)
                               for item in imports)):
                    raise Live2DError("Live2D 设置结构已损坏。")
                try:
                    for config in state["models"].values():
                        ModelConfig.model_validate(config)
                except ValidationError:
                    raise Live2DError("Live2D 每模型设置结构已损坏。") from None
                state["models"] = {model_id: _migrate_legacy_idle(config)
                                   for model_id, config in state["models"].items()}
                self.state.update(state)
                self.imports = imports
            except Live2DError:
                self.load_error = "Live2D 设置文件损坏或无法读取，已使用临时默认设置；原文件保留。请修复或备份并移走 live2d.json 后重启，才能保存设置。"

    def _save(self, state, imports):
        if self.load_error:
            raise Live2DError(self.load_error, "live2d_settings_corrupt", 409)
        self.storage.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.storage.parent,
                                             prefix=".live2d-", suffix=".tmp", delete=False) as output:
                temporary = output.name
                json.dump({"version": 1, "settings": state, "imports": imports}, output, ensure_ascii=False)
                output.flush()
                os.fsync(output.fileno())
            for attempt in range(5):
                try:
                    os.replace(temporary, self.storage)
                    break
                except PermissionError as exc:
                    # Windows readers may briefly open without FILE_SHARE_DELETE.
                    # Retry the atomic replacement, never truncate the destination.
                    if os.name != "nt" or getattr(exc, "winerror", None) not in {5, 32} or attempt == 4:
                        raise
                    time.sleep(0.01 * (attempt + 1))
        except OSError:
            raise Live2DError("无法保存 Live2D 设置，请检查运行目录写入权限。", "live2d_save_failed", 503) from None
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)
        self.state, self.imports = state, imports

    def _add(self, path: Path, model_id: str, source: str, name: str | None = None,
             descriptor: dict | None = None):
        root = path.parent.resolve()
        warnings: list[str] = []
        allowed: set[str] = set()
        value = descriptor if descriptor is not None else _json(path)
        cubism2 = path.name.endswith(".model.json")
        if not cubism2 and value.get("Version") != 3:
            raise Live2DError("仅支持 Cubism 2 model.json 和 Cubism 3+ model3.json 清单。")
        files = value if cubism2 else value.get("FileReferences")
        if not isinstance(files, dict):
            raise Live2DError("模型清单缺少 FileReferences。")
        for key in ("Groups", "HitAreas"):
            if key in value and not isinstance(value[key], list):
                raise Live2DError(f"模型清单 {key} 必须是数组。")
        prefix = f"/api/live2d/models/{model_id}/assets/"

        def asset(relative: Any, required: bool = False, suffixes: tuple[str, ...] = ()):
            try:
                relative = _relative(relative)
                if suffixes and not relative.lower().endswith(suffixes):
                    raise Live2DError(f"资源格式不匹配：{relative}")
                target = _inside(root, relative)
                allowed.add(relative)
                return target
            except Live2DError as exc:
                warnings.append(str(exc))
                if required:
                    return None
                return None

        moc = files.get("model" if cubism2 else "Moc")
        expected = ".moc" if cubism2 else ".moc3"
        if not isinstance(moc, str) or not moc.lower().endswith(expected):
            raise Live2DError(f"模型必须引用 {expected} 格式，不能混用 Core。")
        asset(moc, True, (expected,))
        textures = files.get("textures" if cubism2 else "Textures")
        if not isinstance(textures, list) or not textures or len(textures) > 32 or any(not isinstance(item, str) for item in textures):
            raise Live2DError("模型必须引用 1 至 32 张贴图；MOC 文件本身不足以渲染。")
        texture_info = []
        for texture in textures:
            target = asset(texture, True, (".png", ".jpg", ".jpeg"))
            info: dict[str, Any] = {"file": texture}
            if target:
                info["bytes"] = target.stat().st_size
                try:
                    with target.open("rb") as image:
                        header = image.read(24)
                    if header[:8] == b"\x89PNG\r\n\x1a\n":
                        info["width"], info["height"] = struct.unpack(">II", header[16:24])
                    elif header[:3] != b"\xff\xd8\xff":
                        allowed.discard(texture)
                        warnings.append(f"贴图不是 PNG 或 JPEG 图像：{texture}")
                except (OSError, struct.error):
                    allowed.discard(texture)
                    warnings.append(f"无法读取贴图尺寸：{texture}")
            texture_info.append(info)
        for key in (("physics", "pose") if cubism2 else ("Pose", "DisplayInfo", "UserData")):
            if files.get(key):
                suffix = {"physics": ".physics.json", "pose": ".pose.json", "Physics": ".physics3.json",
                          "Pose": ".pose3.json", "DisplayInfo": ".cdi3.json", "UserData": ".userdata3.json"}[key]
                asset(files[key], suffixes=(suffix,))
        model_files = list(_walk(root)) if not cubism2 else []
        physics: dict[str, Any] = {"file": None, "url": None, "source": None, "status": "unavailable", "candidates": [],
                   "settings": 0, "inputs": [], "outputs": [], "errors": []}
        runtime_descriptor = descriptor
        if not cubism2:
            physics = _physics_binding(root, path.name, moc, files.get("Physics"),
                                       [item.relative_to(root).as_posix() for item in model_files
                                        if item.name.lower().endswith(".physics3.json")])
            if physics["status"] == "bound":
                allowed.add(physics["file"])
                physics["url"] = prefix + quote(physics["file"], safe="/")
            bound_file = physics["file"] if physics["status"] == "bound" else None
            if files.get("Physics") != bound_file:
                runtime_descriptor = copy.deepcopy(value)
                if bound_file:
                    runtime_descriptor["FileReferences"]["Physics"] = bound_file
                else:
                    runtime_descriptor["FileReferences"].pop("Physics", None)
            warnings.extend(f"物理：{error}" for error in physics["errors"])
            if physics["source"] in {"same_stem", "unique"} and physics["status"] == "bound":
                warnings.append(f"已自动绑定物理：{physics['file']}（仅应用运行时索引；原模型清单未修改）。")
        parameter_hints: list[dict[str, str]] = []
        display_info = files.get("DisplayInfo") if not cubism2 else None
        if display_info:
            try:
                relative = _relative(display_info)
                if not relative.lower().endswith(".cdi3.json"):
                    raise Live2DError("参数显示信息必须是 .cdi3.json 文件。")
                document = _json(_inside(root, relative))
                parameters = document.get("Parameters")
                if not isinstance(parameters, list):
                    raise Live2DError("参数显示信息 Parameters 必须为数组。")
                for parameter in parameters:
                    if isinstance(parameter, dict) and isinstance(parameter.get("Id"), str):
                        label, group_id = parameter.get("Name"), parameter.get("GroupId")
                        parameter_hints.append({"id": parameter["Id"], "name": label if isinstance(label, str) else parameter["Id"],
                                                "group": group_id if isinstance(group_id, str) else "", "source": "display_info"})
                labels = {parameter["id"]: parameter["name"] for parameter in parameter_hints}
                physics["input_labels"] = {parameter: labels[parameter] for parameter in physics["inputs"] if parameter in labels}
            except Live2DError as exc:
                warnings.append(f"参数显示信息：{exc}")
        motions: dict[str, dict] = {}
        expressions: dict[str, dict] = {}

        def add_motion(relative, group="未登记", index=0, entry=None, declared=False):
            entry = entry or {}
            target = asset(relative, suffixes=(".motion3.json",))
            if not isinstance(relative, str) or not relative.endswith(".motion3.json"):
                warnings.append("仅支持标准 .motion3.json 动作；其他动画配置尚未兼容。")
                return
            validation: dict[str, Any] = {"parameters": [], "parts": [], "model": [], "errors": []}
            meta = {}
            if target:
                try:
                    animation = _json(target)
                    curves = animation.get("Curves")
                    meta = animation.get("Meta", {})
                    if animation.get("Version") != 3 or not isinstance(curves, list) or not isinstance(meta, dict):
                        raise Live2DError(f"非标准 motion3 动作：{relative}")
                    for curve in curves:
                        key = {"Parameter": "parameters", "PartOpacity": "parts", "Model": "model"}.get(curve.get("Target"))
                        if key and isinstance(curve.get("Id"), str):
                            validation[key].append(curve["Id"])
                except (Live2DError, AttributeError) as exc:
                    validation["errors"].append(str(exc))
            else:
                validation["errors"].append("动作文件缺失或无权读取")
            motion = {"id": _file_id("motion", relative), "name": Path(relative).name.removesuffix(".motion3.json"),
                      "file": relative, "url": prefix + quote(relative, safe="/"), "group": group, "index": index,
                      "declared": declared, "validation": validation, "duration": meta.get("Duration"),
                      "loop": meta.get("Loop", False), "fade_in": entry.get("FadeInTime"), "fade_out": entry.get("FadeOutTime")}
            if entry.get("Sound"):
                if asset(entry["Sound"], suffixes=(".wav", ".mp3", ".ogg", ".m4a", ".webm")):
                    motion.update(sound=entry["Sound"], sound_url=prefix + quote(entry["Sound"], safe="/"))
            motions.setdefault(relative, motion)

        def add_expression(relative, name=None, declared=False):
            target = asset(relative, suffixes=(".exp3.json",))
            if not isinstance(relative, str) or not relative.endswith(".exp3.json"):
                warnings.append("仅支持标准 .exp3.json 表情。")
                return
            errors = []
            if target:
                try:
                    expression = _json(target)
                    if expression.get("Type") != "Live2D Expression" or not isinstance(expression.get("Parameters"), list):
                        raise Live2DError(f"非标准 exp3 表情：{relative}")
                except Live2DError as exc:
                    errors.append(str(exc))
            else:
                errors.append("表情文件缺失或无权读取")
            expressions.setdefault(relative, {"id": _file_id("expression", relative), "name": name or Path(relative).name.removesuffix(".exp3.json"),
                                              "file": relative, "url": prefix + quote(relative, safe="/"), "declared": declared, "errors": errors})

        if not cubism2:
            declared_motions = files.get("Motions", {})
            for group, entries in declared_motions.items() if isinstance(declared_motions, dict) else []:
                if not isinstance(entries, list):
                    continue
                for index, entry in enumerate(entries):
                    if isinstance(entry, dict):
                        add_motion(entry.get("File"), group, index, entry, True)
            declared_expressions = files.get("Expressions", [])
            for entry in declared_expressions if isinstance(declared_expressions, list) else []:
                if isinstance(entry, dict):
                    add_expression(entry.get("File"), entry.get("Name"), True)
            unsupported = []
            for candidate in model_files:
                relative = candidate.relative_to(root).as_posix()
                if candidate.name.endswith(".motion3.json") and relative not in motions:
                    add_motion(relative, index=len(motions))
                elif candidate.name.endswith(".exp3.json") and relative not in expressions:
                    add_expression(relative)
                elif candidate.suffix.lower() in {".vtube", ".vtube.json", ".vts.json"} or "vtube" in candidate.name.lower():
                    unsupported.append(relative)
            if unsupported:
                warnings.append("检测到 VTube Studio 配置；首版仅播放 motion3 / exp3，不把这些配置当作动画。")
        eye, lip = [], []
        for group in value.get("Groups", []):
            if isinstance(group, dict) and group.get("Target") == "Parameter" and isinstance(group.get("Ids"), list):
                if group.get("Name") == "EyeBlink":
                    eye = [item for item in group["Ids"] if isinstance(item, str)]
                elif group.get("Name") == "LipSync":
                    lip = [item for item in group["Ids"] if isinstance(item, str)]
        hit_areas = [{"id": area["Id"], "name": area.get("Name", area["Id"])}
                     for area in value.get("HitAreas", []) if isinstance(area, dict) and isinstance(area.get("Id"), str)]
        descriptor_name = path.name
        if descriptor is None:
            allowed.add(descriptor_name)
        public = {"id": model_id, "name": name or path.name.removesuffix(".model3.json"), "source": source,
                  "format": "cubism2" if cubism2 else "cubism3", "path": str(path),
                  "model_url": prefix + quote(descriptor_name, safe=""), "motions": list(motions.values()),
                  "expressions": list(expressions.values()), "physics": physics, "warnings": warnings,
                  "idle_motion": _idle_motion(list(motions.values())), "parameter_hints": parameter_hints,
                  "capabilities": {"eye_blink": eye, "lip_sync": lip, "hit_areas": hit_areas,
                                   "physics": bool(files.get("physics")) if cubism2 else physics["status"] == "bound",
                                   "pose": bool(files.get("pose" if cubism2 else "Pose")), "textures": texture_info,
                                   "texture_bytes_rgba": sum(t.get("width", 0) * t.get("height", 0) * 4 for t in texture_info)}}
        self.records[model_id] = {"root": root, "allowed": allowed, "public": public,
                                  "virtual": runtime_descriptor, "descriptor_name": descriptor_name}

    def scan(self):
        self.records = {}
        self.catalog_warnings = [self.load_error] if self.load_error else []
        for model_id, relative, name in (
            ("builtin-kurisu-original", "kurisu/kurisu.model.json", "最早红莉栖（Cubism 2 · 无动作）"),
            ("builtin-kurisu-neutral", "kurisu-full/kurisu.model3.json", "当前中立红莉栖（Cubism 3+）"),
        ):
            path = self.builtin / relative
            if path.is_file():
                try:
                    self._add(path, model_id, "builtin", name)
                except Live2DError as exc:
                    self.catalog_warnings.append(f"{name}：{exc}")
        root = self.cubism_root
        candidates: list[tuple[Path, str, dict | None]] = []
        if root.is_dir():
            for path in _walk(root):
                if path.name.endswith(".model3.json"):
                    candidates.append((path, "experimental" if "exports_draft" in path.parts else "catalog", None))
        for imported in self.imports:
            if isinstance(imported, dict) and isinstance(imported.get("path"), str):
                candidates.append((Path(imported["path"]), "imported", imported.get("descriptor")))
        seen = {str(item["root"] / item["descriptor_name"]) for item in self.records.values()}
        for path, source, descriptor in candidates:
            absolute = path.resolve()
            if str(absolute) in seen:
                continue
            seen.add(str(absolute))
            model_id = "model-" + hashlib.sha256(str(absolute).encode("utf-8")).hexdigest()[:24]
            try:
                self._add(absolute, model_id, source, descriptor=descriptor)
                if source == "experimental":
                    public = self.records[model_id]["public"]
                    public["name"] += "（历史草稿 · 未验收）"
                    public["warnings"].append("历史制作实验，仅保留为可选项，尚未通过视觉验收。")
            except (Live2DError, OSError) as exc:
                self.catalog_warnings.append(f"{path.name}：{exc}")

    def catalog(self):
        with self.lock:
            self.scan()
            selected = self.state.get("selected_model")
            effective = selected if selected in self.records else next(iter(self.records), None)
            if selected not in self.records:
                self.catalog_warnings.append("已保存的模型暂时不存在，请检查模型目录；原选择和映射保留，目录恢复后可继续使用。")
            return {"models": [copy.deepcopy(item["public"]) for item in self.records.values()],
                    "settings": copy.deepcopy(self.state), "effective_model": effective,
                    "warnings": self.catalog_warnings.copy()}

    def settings(self):
        with self.lock:
            return copy.deepcopy(self.state)

    def save_settings(self, payload: dict):
        with self.lock:
            if not isinstance(payload, dict) or set(payload) - {"enabled", "selected_model", "models"}:
                raise Live2DError("Live2D 设置包含未知字段。")
            self.scan()
            state = copy.deepcopy(self.state)
            if "enabled" in payload:
                if not isinstance(payload["enabled"], bool):
                    raise Live2DError("enabled 必须是布尔值。")
                state["enabled"] = payload["enabled"]
            if "selected_model" in payload:
                selected = payload["selected_model"]
                if not isinstance(selected, str) or selected not in self.records:
                    raise Live2DError("所选模型已不存在，请重新选择。", "live2d_model_missing", 404)
                state["selected_model"] = selected
            configs = payload.get("models", {})
            if not isinstance(configs, dict) or len(configs) > 200:
                raise Live2DError("每模型设置必须是对象，最多保留 200 套。")
            for model_id, config in configs.items():
                if model_id not in self.records:
                    # A disconnected imported drive may leave saved models. Keep them untouched.
                    if config == state["models"].get(model_id):
                        continue
                    raise Live2DError("配置对应的模型不存在。", "live2d_model_missing", 404)
                try:
                    parsed = ModelConfig.model_validate(_migrate_legacy_idle(config)).model_dump()
                except ValidationError:
                    raise Live2DError("Live2D 映射、参数或坐标格式无效，请检查范围。") from None
                model = self.records[model_id]["public"]
                motion_ids = {item["id"] for item in model["motions"]}
                expression_ids = {item["id"] for item in model["expressions"]}
                for event, mapping in parsed["mappings"].items():
                    if event not in EVENTS or (mapping["motion"] and mapping["motion"] not in motion_ids) or (mapping["expression"] and mapping["expression"] not in expression_ids):
                        raise Live2DError("映射引用了未知事件、动作或表情。")
                for effect in (parsed["eye_blink"], parsed["lip_sync"]):
                    if any(not item or len(item) > 200 for item in effect["parameters"]):
                        raise Live2DError("眨眼或口型参数 ID 无效。")
                if any(region["event"] not in EVENTS or region["x"] + region["width"] > 1.00001 or region["y"] + region["height"] > 1.00001 for region in parsed["touch_regions"]):
                    raise Live2DError("触摸区域必须位于预览范围内，并使用已知事件。")
                hit_ids = {item["id"] for item in model["capabilities"]["hit_areas"]}
                if any(key not in hit_ids or event is not None and event not in EVENTS for key, event in parsed["hit_areas"].items()):
                    raise Live2DError("HitArea 映射引用了未知区域或事件。")
                state["models"][model_id] = parsed
            self._save(state, self.imports)
            return copy.deepcopy(self.state)

    def register(self, payload: dict):
        with self.lock:
            if not isinstance(payload, dict) or set(payload) - {"path", "moc", "textures"}:
                raise Live2DError("模型注册参数无效。")
            raw = payload.get("path")
            if not isinstance(raw, str) or not raw or len(raw) > 2048 or "\x00" in raw:
                raise Live2DError("请输入运行 Amadeus 的本机模型目录或模型清单路径。")
            path = Path(raw).expanduser()
            if not path.is_absolute():
                raise Live2DError("模型目录需要本机绝对路径。")
            path = path.resolve()
            if not path.exists():
                raise Live2DError("该本机模型目录或文件不存在。", "live2d_model_missing", 404)
            if path.is_file():
                if not path.name.endswith((".model3.json", ".model.json")):
                    raise Live2DError("请选择模型目录、model3.json 或 Cubism 2 model.json。")
                selected = [path]
            else:
                selected = [candidate for candidate in _walk(path) if candidate.name.endswith((".model3.json", ".model.json"))]
            descriptor = None
            if not selected:
                moc, textures = payload.get("moc"), payload.get("textures")
                if not moc or not isinstance(textures, list) or not textures:
                    raise Live2DError("目录没有模型清单。MOC3 本身不足以渲染：请填写相对 MOC3 路径和对应贴图路径；其他物理和动作可在完整清单中声明。", "live2d_resources_required")
                if not isinstance(moc, str) or not moc.endswith(".moc3"):
                    raise Live2DError("裸模型导入需要 .moc3 文件。")
                _inside(path, moc)
                for texture in textures:
                    if not isinstance(texture, str) or not texture.lower().endswith((".png", ".jpg", ".jpeg")):
                        raise Live2DError("贴图需为 PNG 或 JPEG 文件。")
                    _inside(path, texture)
                descriptor = {"Version": 3, "FileReferences": {"Moc": moc, "Textures": textures}}
                selected = [path / "amadeus-import.model3.json"]
            if len(selected) > 100:
                raise Live2DError("一次最多登记 100 份清单，请选择具体模型目录。")
            imports = copy.deepcopy(self.imports)
            for candidate in selected:
                model_id = "model-" + hashlib.sha256(str(candidate.resolve()).encode("utf-8")).hexdigest()[:24]
                self._add(candidate, model_id, "imported", descriptor=descriptor)
                existing = next((item for item in imports if item["path"] == str(candidate)), None)
                entry: dict[str, Any] = {"path": str(candidate)}
                if descriptor:
                    entry["descriptor"] = descriptor
                if existing:
                    imports.remove(existing)
                imports.append(entry)
            self._save(self.state, imports)
            return self.catalog()

    def remove(self, model_id: str):
        with self.lock:
            self.scan()
            record = self.records.get(model_id)
            imported = next((item for item in self.imports
                             if "model-" + hashlib.sha256(str(Path(item["path"]).resolve()).encode("utf-8")).hexdigest()[:24] == model_id), None)
            if not record and not imported:
                raise Live2DError("模型记录不存在。", "live2d_model_missing", 404)
            if record and record["public"]["source"] != "imported":
                raise Live2DError("内置和自动扫描模型保留在目录中；只能移除手动登记记录。")
            imports = [item for item in self.imports if item != imported]
            state = copy.deepcopy(self.state)
            state["models"].pop(model_id, None)
            if state["selected_model"] == model_id:
                state["selected_model"] = "builtin-kurisu-neutral"
            self._save(state, imports)
            return self.catalog()

    def asset(self, model_id: str, relative: str):
        with self.lock:
            if model_id not in self.records:
                self.scan()
            record = self.records.get(model_id)
            if not record:
                raise Live2DError("模型不存在，请刷新模型列表。", "live2d_model_missing", 404)
            relative = _relative(relative)
            if record["virtual"] and relative == record["descriptor_name"]:
                return copy.deepcopy(record["virtual"])
            if relative not in record["allowed"]:
                raise Live2DError("该文件不是已登记模型资源。", "live2d_asset_denied", 403)
            return _inside(record["root"], relative)

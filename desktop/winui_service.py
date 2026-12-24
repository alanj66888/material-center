"""WinUI 专用子进程：通过继承的标准管道复用索引与 NAS 协作。"""

import argparse
import concurrent.futures
import json
import os
import sys
import threading
from importlib import import_module
from pathlib import Path

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from desktop.native_backend import LocalService, ServiceError, can_copy_h264, data_directory, preferred_stream_mode
from desktop.native_folders import sort_folders
from desktop.native_workspace import RootAvailability, Workspace
from desktop.native_grid_cache import GridCacheBuilder
from desktop.ai_organizer import Organizer, organizer_defaults
from desktop.ai_queue import OrganizerQueue
from desktop.ai_assistant import Assistant
from desktop.ai_model_profiles import ModelProfiles
from design_previews import ANIMATE, ARCHIVED_ARTBOARDS, ILLUSTRATOR, INDESIGN, DesignPreviewUnavailable, bind_project_previews, project_preview_revision
from mesh_previews import ANIMATED_MESH_FORMATS, MESH_VIEWS
from usd_previews import USD_FORMATS


def matches_preview_revision(row, reference):
    if "project_preview_revision" not in reference:
        return True
    expected = reference["project_preview_revision"]
    return row.get("project_preview_revision") == expected or (
        row["ext"] in {"fbx", "idml"} and project_preview_revision(row, include_fbx=False, include_idml=False) == expected
    )


class Bridge:
    def __init__(self, directory, *, workspace_name="winui"):
        from after_effects_render import AfterEffectsRenderer
        from illustrator_render import IllustratorRenderer
        from indesign_render import InDesignRenderer
        from premiere_render import PremiereRenderer

        directory.mkdir(parents=True, exist_ok=True)
        # 桌面批量请求携带完整路径身份；给本机专用接口留出路径校验空间。
        self.service = LocalService(
            directory, request_limit=16 << 20, video_streams=True
        )
        self.after_effects_renderer = AfterEffectsRenderer(self.service.media)
        self.illustrator_renderer = IllustratorRenderer(self.service.media)
        self.indesign_renderer = InDesignRenderer(self.service.media)
        self.premiere_renderer = PremiereRenderer(self.service.media)
        self.availability = RootAvailability(lambda: None)
        self.grid_cache = GridCacheBuilder(self.service)
        self.organizer = Organizer(self.service, directory)
        self.ai_queue = OrganizerQueue(self.service, directory)
        self.assistant = Assistant(self.service, self.ai_queue, directory)
        self.model_profiles = ModelProfiles(directory)
        self.workspace = Workspace(directory)
        self.workspace_name = workspace_name
        self.workspace.path = directory / f"{workspace_name}-workspace.json"
        self.directory = directory
        self.catalog_lock = threading.Lock()
        self.root_lock = threading.Lock()
        self.directory_rows = None
        self.directory_revision = 0
        self.root_names = ()
        self.root_order = {}
        self.ordered_directories = None
        self.cancelled = threading.Event()
        if workspace_name == "swiftui":
            from desktop.native_source_watch import SourceMonitor
            self.source_monitor = SourceMonitor()
        else:
            self.source_monitor = None

    def asset(self, parameters):
        service = self.service
        if parameters.get("trash"):
            return service.trash_asset(parameters["root"], parameters["id"])
        with service.backend.db() as connection:
            row = connection.execute(
                "SELECT * FROM files WHERE id=? AND missing=0", (parameters["id"],)
            ).fetchone()
            if row is None or row["path"] != parameters.get("path") or (
                "preview_identity" in parameters and row["preview_identity"] != parameters["preview_identity"]
            ):
                raise ValueError("素材已移动或移除，请重新选择")
            row = dict(row)
            bind_project_previews(connection, (row,), for_render=True)
            if not matches_preview_revision(row, parameters):
                raise ServiceError("工程预览已更新，请重新选择", 409)
            return row

    def dispatch(self, method, parameters):
        service = self.service
        if method == "ai-model-list":
            return self.model_profiles.list()
        if method == "ai-model-save":
            return self.model_profiles.save(**parameters)
        if method == "ai-model-delete":
            return self.model_profiles.delete(parameters.get("profile"))
        if method == "ai-model-test":
            return self.model_profiles.test(**parameters)
        if method == "ai-model-probe":
            return self.model_profiles.probe(**parameters)
        if method == "assistant-state":
            return self.assistant.state(**parameters)
        if method == "assistant-history-search":
            return self.assistant.search_history(**parameters)
        if method == "assistant-conversation":
            return self.assistant.conversation(**parameters)
        if method == "assistant-templates":
            return self.assistant.list_templates()
        if method == "assistant-template-save":
            return self.assistant.save_template(**parameters)
        if method == "assistant-template-delete":
            return self.assistant.delete_template(parameters.get("template"))
        if method == "assistant-progress":
            return self.assistant.status()
        if method == "assistant-run":
            values = dict(parameters)
            vision_choice = values.pop("vision_profile", None) or ""
            credential_endpoint = values.pop("credential_endpoint", None)
            prompt = values.get("text")
            local = values.get("local_only") or values.get("budget") == 0 or (
                isinstance(prompt, str) and self.assistant.local_command(prompt.strip()))
            if not local:
                chat_choice = values.get("profile") or ""
                config = (self.model_profiles.chosen("chat", None if chat_choice == "default" else chat_choice,
                          with_key=not values.get("api_key")) if chat_choice else None)
                values.update(profile=config["id"] if config else None, chat_choice=chat_choice)
                if not config and values.get("api_key") and credential_endpoint:
                    raise ValueError("原助手连接已不可用，请重新选择连接并填写临时密钥。")
                if config:
                    if values.get("api_key") and credential_endpoint is not None and credential_endpoint != config["endpoint"]:
                        raise ValueError("助手连接地址已变化。请重新打开模型设置并填写这次使用的密钥。")
                    values.update(endpoint=config["endpoint"], model=config["model"],
                                  api_key=values.get("api_key") or config.get("api_key", ""),
                                  reply_mode=config["reply_mode"])
                context = values.get("context")
                if context is None or isinstance(context, dict):
                    config = self.model_profiles.chosen("vision", vision_choice or None)
                    context = dict(context or {})
                    recognition = context.get("recognition")
                    recognition = dict(recognition) if isinstance(recognition, dict) else {}
                    recognition["choice"] = vision_choice
                    if config:
                        recognition.update(endpoint=config["endpoint"], model=config["model"],
                                           profile=config["id"], name=config["name"])
                    context["recognition"] = recognition
                    values["context"] = context
            return self.assistant.run(**values)
        if method == "assistant-cancel":
            return self.assistant.cancel(parameters.get("request_id"), parameters.get("turn_id"))
        if method == "assistant-review":
            return self.assistant.resolve(parameters["plan"], parameters["approve"], parameters.get("excluded"))
        if method == "assistant-undo":
            return self.assistant.undo(parameters["plan"], parameters.get("excluded"))
        if method == "assistant-results":
            return self.assistant.read_results(**parameters)
        if method == "assistant-clips":
            return self.assistant.read_clips(**parameters)
        if method == "assistant-clip-asset":
            row = self.asset(parameters)
            if row["kind"] not in {"audio", "video"}:
                raise ValueError("当前素材不支持播放片段。")
            return row
        if method == "assistant-result-query":
            return self.assistant.result_query(**parameters)
        if method == "assistant-plan-items":
            return self.assistant.plan_items(parameters["plan"], parameters.get("offset", 0), parameters.get("undo", False))
        if method == "connect-smb":
            return self.connect_smb(parameters)
        if method == "watch-source" and self.source_monitor is not None:
            return self.watch_source(parameters)
        if method == "ai-job-create":
            values = dict(parameters)
            if "snapshot" in values or "scope_label" in values:
                raise ValueError("请从助手内审核并创建指定范围的识别任务。")
            if values.get("profile"):
                config = self.model_profiles.chosen("vision", values["profile"])
                values.update(endpoint=config["endpoint"], model=config["model"])
            return self.ai_queue.create(**values)
        if method == "ai-jobs":
            return self.ai_queue.list()
        if method == "ai-job-status":
            state = self.ai_queue.status(parameters["job"])
            state["has_saved_key"] = bool(state["profile"] and self.model_profiles.job_key(state["profile"], state["endpoint"]))
            return state
        if method == "ai-job-run":
            state = self.ai_queue.status(parameters["job"])
            key = parameters.get("api_key", "")
            if not key and state["profile"] and state["budget"] > state["spent"]:
                key = self.model_profiles.job_key(state["profile"], state["endpoint"], read=True)
            return self.ai_queue.run(parameters["job"], key,
                                     retry=parameters.get("retry", False), approved_budget=parameters.get("approved_budget"))
        if method == "ai-job-pause":
            return self.ai_queue.pause(parameters["job"])
        if method == "ai-job-budget":
            return self.ai_queue.set_budget(parameters["job"], parameters["budget"])
        if method == "ai-job-review":
            return self.ai_queue.review(parameters["job"], parameters.get("after", 0))
        if method == "ai-job-apply":
            return self.ai_queue.apply(parameters["job"], parameters["choices"], discard=parameters.get("discard", False))
        if method == "ai-plan":
            profile = parameters.get("profile")
            config = self.model_profiles.chosen("vision", profile) if profile else None
            endpoint = config["endpoint"] if config else parameters["endpoint"]
            model = config["model"] if config else parameters["model"]
            return self.organizer.prepare(endpoint, model,
                                          parameters["targets"], parameters["limit"],
                                          share=parameters.get("share", False), profile=profile)
        if method == "ai-run":
            identifier = parameters["plan"]
            key = parameters.get("api_key", "")
            if not key:
                with self.organizer.lock:
                    plan = self.organizer.require_plan(identifier)
                if plan.profile and plan.pending:
                    key = self.model_profiles.job_key(plan.profile, plan.endpoint, read=True)
            return self.organizer.run(identifier, key)
        if method == "ai-cancel":
            return self.organizer.cancel(parameters["plan"])
        if method == "ai-status":
            return self.organizer.status(parameters["plan"])
        if method == "ai-apply":
            return self.organizer.apply(parameters["plan"], parameters["choices"])
        if method == "stream-release":
            service.streams.release(
                parameters.get("lease"), invalid=parameters.get("invalid", False)
            )
            return {"ok": True}
        if method == "stream-status":
            return service.streams.status(parameters.get("lease"))
        if method == "playback-focus":
            identifier = parameters.get("id")
            identifiers = parameters.get("ids")
            if identifiers is None:
                identifiers = [] if identifier is None else [identifier]
            service.playback_focus(service.preview_client, identifiers[:3])
            return {}
        if method == "catalog":
            with self.catalog_lock:
                result = service.backend.catalog_snapshot(service.http.trash_snapshots)
                browse_revision = result["browse_revisions"]["items"]

                def sort(rows, name):
                    return sort_folders(rows, "name-asc", name, lambda row: row["count"])

                root_names = tuple((row["id"], row["path"]) for row in result["roots"])
                if root_names != self.root_names:
                    self.root_order = {
                        row["id"]: order
                        for order, row in enumerate(
                            sort(result["roots"], lambda row: Path(row["path"]).name)
                        )
                    }
                    self.root_names = root_names
                directories = result["directories"]
                if directories is not self.directory_rows and directories != self.directory_rows:
                    self.ordered_directories = None
                    self.directory_revision += 1
                self.directory_rows = directories
                with self.root_lock:
                    self.availability.update(result["roots"])
                    self.availability.poll()
                    result["roots"] = [
                        {
                            **root,
                            "available": self.availability.status(root),
                            "name_order": self.root_order[root["id"]],
                        }
                        for root in result["roots"]
                    ]
                # 标签和评分会更新素材版本，不必反复排序或传输相同的目录树。
                known_revision = parameters.get("known_directory_revision")
                result["directory_revision"] = self.directory_revision
                if parameters.get("include_directories", True) and (
                    type(known_revision) is not int or known_revision != self.directory_revision
                ):
                    # 首屏只请求摘要时，不提前对全库目录排序。
                    if self.ordered_directories is None:
                        self.ordered_directories = [
                            {**row, "name_order": order}
                            for order, row in enumerate(sort(directories, lambda row: row["folder"].rsplit("/", 1)[-1]))
                        ]
                    result["directories"] = self.ordered_directories
                else:
                    result.pop("directories")
                result["scan_phase"] = service.backend.SCANS.status().get("phase")
                result["thumbnail_cache"] = self.grid_cache.observe(
                    result["roots"], browse_revision
                )
                return result
        if method == "items":
            first_poster = parameters.pop("poster_start", None)
            poster_keys = parameters.pop("poster_keys", False)
            page = service.catalog_items(parameters)
            if poster_keys is True:
                # 路径、大小和修改时间都来自索引，生成缓存标识时不访问磁盘。
                for row in page["files"]:
                    if row["kind"] != "other":
                        row["poster_cache_key"] = service.media.cache_path(row, poster=True).name
            elif type(first_poster) is int and first_poster >= 0:
                self.include_page_posters(page, first_poster)
            return page
        if method == "poster-cache":
            return self.visible_poster_paths(parameters["assets"])
        if method == "folder-covers":
            return service.cached_folder_covers(parameters["folders"])
        if method == "grid-cache-focus":
            self.grid_cache.prefer(parameters.get("root"), parameters.get("folder", ""))
            return {}
        if method == "grid-cache-start":
            self.grid_cache.set_enabled(True)
            return {"ok": True}
        if method == "grid-cache-config":
            enabled = parameters.get("enabled")
            if type(enabled) is not bool:
                raise ValueError("无效的缩略图缓存设置")
            self.grid_cache.set_enabled(enabled)
            return {"ok": True}
        if method == "ai-defaults":
            return organizer_defaults(
                parameters.get("endpoint"), parameters.get("model"),
                parameters.get("limit"), parameters.get("share"),
            )
        if method == "active-root-health":
            with self.root_lock:
                root = parameters if parameters.get("id") is not None else None
                self.availability.focus(root)
                self.availability.poll()
                return {"available": self.availability.status(root) if root else None}
        if method == "retry-root":
            with self.root_lock:
                self.availability.recheck(parameters["path"])
                self.availability.poll()
            service.backend.TAG_NOTIFICATIONS.notify()
            return {"ok": True}
        if method == "action":
            action = parameters.pop("action")
            if action == "scan-start":
                if self.workspace_name == "swiftui" and sys.platform == "darwin" and not parameters.get("reconcile"):
                    from desktop.native_smb import mac_smb
                    try:
                        mounted = mac_smb().mount_location(parameters.get("path", ""))
                    except (OSError, ValueError, TypeError):
                        mounted = None
                    if mounted:
                        return service.backend.start_catalog_scan(parameters, smb=(mounted, mounted))
                return service.backend.start_catalog_scan(parameters)
            if action not in {
                "update",
                "rename",
                "tags",
                "rating",
                "recycle",
                "restore",
                "purge",
                "remove",
                "open",
                "reveal",
                "sync-tags",
                "wait-tags",
                "shared-enable",
            }:
                raise ValueError("不支持的操作")
            return service.post(action, **parameters)
        if method == "scan_status":
            if "wait_ms" in parameters:
                wait_ms = parameters["wait_ms"]
                identifier = parameters.get("id")
                if type(wait_ms) is not int or not 0 <= wait_ms <= 250 or not isinstance(identifier, str) or not identifier:
                    raise ValueError("无效的扫描等待参数")
                return service.backend.SCANS.status(identifier, wait=wait_ms / 1000)
            return service.request("/api/scan-status", query=parameters)
        if method == "trash":
            return service.request("/api/trash")
        if method == "selection":
            return service.selection_rows(parameters["query"], parameters["ids"])
        if method == "asset-location":
            return service.asset_location(
                parameters["id"], parameters["path"], parameters["sort"], query=parameters.get("query")
            )
        if method == "source-changes":
            result = service.backend.refresh_catalog_entries(
                parameters["source"], parameters["entries"], parameters.get("renames", ()), parameters.get("tracked", ())
            )
            return result if result is not None else {"busy": True}
        if method == "selection_paths":
            paths = parameters["paths"]
            if not isinstance(paths, list) or len(paths) > 5000:
                raise ValueError("最多选择 5000 个素材")
            identifiers = []
            with service.backend.db() as connection:
                for start in range(0, len(paths), 400):
                    batch = paths[start : start + 400]
                    slots = ",".join("?" for _ in batch)
                    identifiers.extend(
                        row[0]
                        for row in connection.execute(
                            f"SELECT id FROM files WHERE path IN ({slots}) AND missing=0",
                            batch,
                        )
                    )
            return service.selection_rows(parameters["query"], identifiers)
        if method == "hover_focus":
            service.hover_focus(parameters["ids"])
            return {"ok": True}
        if method in {"after-effects-frame-start", "premiere-frame-start"}:
            row = self.asset(parameters)
            if parameters.get("trash"):
                raise ValueError("回收站素材当前仅显示封面")
            premiere = method == "premiere-frame-start"
            renderer = self.premiere_renderer if premiere else self.after_effects_renderer
            return renderer.start(
                row, parameters.get("sequence" if premiere else "composition"), parameters.get("offset"),
                cached_only=bool(parameters.get("cached_only")), refresh=bool(parameters.get("refresh")),
            )
        if method == "illustrator-artboards-start":
            row = self.asset(parameters)
            if parameters.get("trash") or row["ext"] not in ILLUSTRATOR:
                raise ValueError("请选择 Illustrator 工程")
            return self.illustrator_renderer.start_artboards(row, cached_only=bool(parameters.get("cached_only")))
        if method in {"illustrator-artboards-status", "illustrator-artboards-cancel"}:
            return self.illustrator_renderer.status(parameters.get("job"), cancel=method.endswith("-cancel"))
        if method == "indesign-pages-start":
            row = self.asset(parameters)
            if parameters.get("trash") or row["ext"] not in INDESIGN:
                raise ValueError("请选择 InDesign 工程")
            cached_only = bool(parameters.get("cached_only"))
            if not cached_only and row.get("idml_references_pending"):
                # Adobe 生成整份工程的预览，已有的首页封面与该任务无关。
                row = service.backend.prepare_linked_poster(row, document_page=1)
            return self.indesign_renderer.start_pages(row, cached_only=cached_only)
        if method in {"indesign-pages-status", "indesign-pages-cancel"}:
            return self.indesign_renderer.status(parameters.get("job"), cancel=method.endswith("-cancel"))
        if method in {"premiere-sequence-start", "after-effects-composition-start"}:
            row = self.asset(parameters)
            if parameters.get("trash"):
                raise ValueError("回收站素材当前仅显示封面")
            premiere = method == "premiere-sequence-start"
            start = self.premiere_renderer.start_sequence if premiere else self.after_effects_renderer.start_composition
            return start(
                row, parameters.get("sequence" if premiere else "composition"), cached_only=bool(parameters.get("cached_only")),
                refresh=bool(parameters.get("refresh")),
            )
        if method in {"mesh-frame", "fbx-frame"}:
            return self.mesh_frame(parameters)
        if method in {"after-effects-frame-status", "after-effects-frame-cancel",
                      "premiere-frame-status", "premiere-frame-cancel"}:
            renderer = self.premiere_renderer if method.startswith("premiere-") else self.after_effects_renderer
            return renderer.status(
                parameters.get("job"), cancel=method.endswith("-cancel"),
            )
        if method in {"photoshop-layers", "xcf-layers", "clip-layers", "affinity-layers", "procreate-layers", "raster-layers",
                      "after-effects-timeline", "premiere-timeline",
                      "fcpxml-timeline", "resolve-timeline", "animate-frames"}:
            row = self.asset(parameters)
            if parameters.get("trash"):
                raise ValueError("回收站素材当前仅显示封面")
            if method == "photoshop-layers":
                options = {"layer": parameters.get("layer")}
                target = service.media.photoshop_cache_path(row, options["layer"])
                preview = service.media.photoshop_preview
            elif method == "xcf-layers":
                options = {"layer": parameters.get("layer")}
                target = service.media.xcf_cache_path(row, options["layer"])
                preview = service.media.xcf_preview
            elif method == "clip-layers":
                options = {"layer": parameters.get("layer")}
                target = service.media.clip_cache_path(row, options["layer"])
                preview = service.media.clip_preview
            elif method == "affinity-layers":
                options = {"layer": parameters.get("layer")}
                target = service.media.affinity_cache_path(row, options["layer"])
                preview = service.media.affinity_preview
            elif method == "procreate-layers":
                options = {"layer": parameters.get("layer")}
                target = service.media.procreate_cache_path(row, options["layer"])
                preview = service.media.procreate_preview
            elif method == "raster-layers":
                options = {"layer": parameters.get("layer")}
                target = service.media.raster_layer_cache_path(row, options["layer"])
                preview = service.media.raster_layer_preview
            elif method == "after-effects-timeline":
                options = {"composition": parameters.get("composition")}
                target = service.media.after_effects_cache_path(row, options["composition"])
                preview = service.media.after_effects_preview
            elif method == "premiere-timeline":
                options = {"sequence": parameters.get("sequence")}
                target = service.media.premiere_cache_path(row, options["sequence"])
                preview = service.media.premiere_preview
            elif method == "resolve-timeline":
                options = {"sequence": parameters.get("sequence")}
                target = service.media.resolve_cache_path(row, options["sequence"])
                preview = service.media.resolve_preview
            elif method == "animate-frames":
                options = {"scene": parameters.get("scene")}
                target = service.media.animate_frames_path(row, options["scene"])
                preview = service.media.animate_frames
            else:
                options = {"sequence": parameters.get("sequence")}
                target = service.media.fcpxml_cache_path(row, options["sequence"])
                preview = service.media.fcpxml_preview
            cached_only = bool(parameters.get("cached_only"))
            if cached_only or target.is_file():
                return preview(row, cached_only=cached_only, **options)
            backend = service.backend
            queue = backend.PREVIEWS
            key = (str(target),)
            try:
                return queue.submit(
                    key, row["id"],
                    lambda: preview(row, cancelled=lambda: not queue.wanted(key), **options),
                    client=service.quick_client if parameters.get("quick") else service.preview_client,
                    interactive=True, priority=0,
                ).result(timeout=70)
            except (backend.PreviewBusy, backend.MediaCancelled) as error:
                raise ServiceError(str(error), 429) from error
        if method == "image-animation":
            row = self.asset(parameters)
            target = service.media.animation_path(row)
            backend = service.backend
            with backend.cache_maintenance.pin(target.parent):
                if target.is_file():
                    backend.cache_maintenance.touch(target.parent)
                    return service.media.animation_result(target)
                if parameters.get("cached_only"):
                    # 旧版已经缓存过的动图，断网升级后也能打开。
                    legacy = service.media.cache_path(row, poster=True) / "animation-v1.gif"
                    with backend.cache_maintenance.pin(legacy.parent):
                        if legacy.is_file():
                            backend.cache_maintenance.touch(legacy.parent)
                            return service.media.animation_result(legacy)
                    return {"path": None}
                queue = backend.PREVIEWS
                key = (str(target),)
                try:
                    target = queue.submit(
                        key, row["id"], lambda: service.media.animated_preview(row, cancelled=lambda: not queue.wanted(key)),
                        client=service.quick_client if parameters.get("quick") else service.preview_client,
                        interactive=True, priority=0,
                    ).result(timeout=70)
                except (backend.PreviewBusy, backend.MediaCancelled) as error:
                    raise ServiceError(str(error), 429) from error
                return service.media.animation_result(target)
        if method in {"poster", "metadata", "playback", "source", "hover_frame"}:
            row = self.asset(parameters)
            readable = parameters.get("readable", True)
            if method == "source" and parameters.get("media_only") is True:
                if row["kind"] not in {"audio", "video"}:
                    raise ValueError("仅音频和视频可直接选择播放源")
                return service.playback_source(row, readable=readable, warm_only=parameters.get("warm_only") is True)
            if row["kind"] == "project" and method in {"source", "playback"}:
                if row["ext"] == "procreate" and readable and not row.get("project_preview_video"):
                    target = service.media.procreate_timelapse_path(row)
                    queue = service.backend.PREVIEWS
                    key = (str(target),)
                    try:
                        video = queue.submit(
                            key, row["id"],
                            lambda: service.media.project_video(row, cancelled=lambda: not queue.wanted(key)),
                            client=service.quick_client if parameters.get("quick") else service.preview_client,
                            interactive=True, priority=0,
                        ).result(timeout=85)
                    except (service.backend.PreviewBusy, service.backend.MediaCancelled) as error:
                        raise ServiceError(str(error), 429) from error
                else:
                    video = service.media.project_video(row, readable=readable)
                if video is None:
                    raise DesignPreviewUnavailable("工程暂无可播放的预览视频")
                row, readable = video, True
            if method == "hover_frame":
                position = min(80, max(0, int(parameters["position"])))
                if row["kind"] != "video":
                    raise ValueError("仅视频支持滑动预览")
                _, duration = service.hover_frame(row, position)
                return {
                    "path": str(
                        service.media.cache_path(row) / f"frame-{position}.jpg"
                    ),
                    "duration": duration,
                }
            if method == "source":
                if row["kind"] in {"audio", "video"}:
                    return service.playback_source(row, readable=readable)
                return {"path": row["path"]}
            if method == "metadata":
                extension = row.get("ext")
                metadata = service.information(
                    row,
                    interactive=parameters.get("interactive", True),
                    readable=readable,
                )
                if extension == "procreate":
                    cached = service.media.procreate_timelapse_path(row).is_file()
                    return {**metadata, "motion_preview": cached or bool(readable and (
                        row.get("project_preview_video") or metadata.get("procreate_timelapse")
                    )), "motion_preview_cached": cached}
                if row.get("project_preview_video"):
                    metadata = {**metadata, "motion_preview": True}
                if extension in ILLUSTRATOR and readable and (
                    metadata.get("illustrator_preview_kind") not in {"pdf", "rendered"}
                ) and self.illustrator_renderer.find_renderer() is not None:
                    return {**metadata, "document_render_available": True}
                if extension in INDESIGN and readable and (
                    not metadata.get("document_preview_generated")
                ) and self.indesign_renderer.find_renderer() is not None:
                    return {**metadata, "document_render_available": True}
                if sys.platform == "win32" and row["kind"] == "video":
                    mode = preferred_stream_mode(metadata, audio=False, windows=True, extension=extension)
                    if mode:
                        return {**metadata, "preview_mode": mode}
                return metadata
            if method == "playback":
                previous = parameters.get("previous", "original")
                offset = parameters.get("seek_ms")
                if offset is not None and row["kind"] in {"audio", "video"}:
                    mode = "stream-audio" if row["kind"] == "audio" else "stream-encode"
                    stream = service.playback_stream(row, mode, offset_ms=offset)
                    if stream:
                        return stream
                elif row["kind"] == "audio" and previous == "original":
                    stream = service.playback_stream(row, "stream-audio")
                    if stream:
                        return stream
                elif row["kind"] == "video" and previous in {"original", "stream-copy"}:
                    can_remux = previous == "original" and not parameters.get("force_video_encoding")
                    # 已确定要重新编码时，不为选择封装方式额外探测一次 NAS。
                    if can_remux:
                        # 侧栏详情正在探测同一素材时，直接等它的结果，避免 FFmpeg 重复读取原片。
                        try:
                            metadata = service.information(row, interactive=True, require_video_format=True)
                        except ServiceError as error:
                            if error.status != 429:
                                raise
                            metadata = service.media.metadata(row, require_video_format=True)
                    else:
                        metadata = service.information(row, readable=False)
                    mode = "stream-encode"
                    if can_remux and can_copy_h264(metadata):
                        mode = "stream-copy"
                    stream = service.playback_stream(
                        row, mode, copy_audio=metadata.get("audio_codec") == "aac"
                    )
                    if stream:
                        return stream
                client = (
                    service.quick_client
                    if parameters.get("quick")
                    else service.preview_client
                )
                return {"path": str(service.playback_copy(row, client)), "mode": "file"}
            mesh_view = parameters.get("mesh_view")
            document_page = parameters.get("document_page")
            document_frame = parameters.get("document_frame")
            if (mesh_view is not None or document_page is not None or document_frame is not None) and parameters.get("trash"):
                raise ValueError("回收站素材当前仅显示封面")
            target = service.media.poster_path(row, mesh_view=mesh_view, document_page=document_page, document_frame=document_frame)
            grid = not parameters.get("trash") and parameters.get("grid", False)
            if grid:
                compact = service.media.poster_path(row, grid=True, mesh_view=mesh_view, document_page=document_page,
                                                    document_frame=document_frame)
                if compact.is_file():
                    target = compact
            if parameters.get("cached_only"):
                if not target.is_file():
                    if row["ext"] == "xfl" and "xfl_assets_revision" in row and not parameters.get("trash"):
                        if document_page is None:
                            return {"path": service.cached_poster_path(row, allow_legacy=True)}
                        legacy = service.media.poster_path(row, document_page=document_page, document_frame=document_frame,
                                                          legacy_poster=True)
                        if legacy.is_file():
                            service.backend.cache_maintenance.touch(legacy.parent)
                            return {"path": str(legacy)}
                    if row["ext"] in USD_FORMATS | {"glb", "gltf", "fbx"} and not parameters.get("trash"):
                        # 素材库离线时，升级前的视角仍可读取。
                        if mesh_view is None:
                            return {"path": service.cached_poster_path(row, allow_legacy=True)}
                        target = service.media.poster_path(row, mesh_view=mesh_view, legacy_poster=True)
                        if target.is_file():
                            service.backend.cache_maintenance.touch(target.parent)
                            return {"path": str(target)}
                    if not grid and not parameters.get("trash") and service.media.cached_generated_document(row):
                        try:
                            target = service.thumbnail(row, path_only=True, interactive=True,
                                                       document_page=document_page, local_document_only=True)
                        except DesignPreviewUnavailable:
                            return {"path": None}
                        return {"path": str(target)}
                    if row["ext"] in ILLUSTRATOR and mesh_view is None and not document_page and not parameters.get("trash"):
                        return {"path": service.cached_poster_path(row, allow_legacy=True)}
                    if row.get("idml_references_pending") and not parameters.get("trash"):
                        target = service.media.poster_path(row, grid=grid, document_page=document_page, legacy_poster=True)
                        if target.is_file():
                            service.backend.cache_maintenance.touch(target.parent)
                            return {"path": str(target)}
                    same_as_cover = document_page is None or (
                        document_page == 0 and row["ext"] not in ARCHIVED_ARTBOARDS | ANIMATE
                    )
                    return {
                        "path": service.cached_poster_path(row)
                        if mesh_view is None and same_as_cover and not grid and not parameters.get("trash") else None
                    }
                service.backend.cache_maintenance.touch(target.parent)
                return {"path": str(target)}
            if parameters.get("trash"):
                service.trash_poster(row)
            else:
                if target.is_file() and not row.get("idml_references_pending"):
                    service.backend.cache_maintenance.touch(target.parent)
                else:
                    interactive = bool(parameters.get("interactive"))
                    nearby = bool(parameters.get("nearby"))
                    client = (
                        service.quick_client if parameters.get("quick")
                        else service.quick_nearby_client if nearby
                        else service.preview_client if interactive
                        else service.gallery_client
                    )
                    # WinUI 读取本机文件，服务层等待对应的解码完成。
                    try:
                        target = service.thumbnail(
                            row, path_only=True, grid=grid, client=client, interactive=interactive,
                            priority=3 if nearby or parameters.get("prefetch") else 2,
                            mesh_view=mesh_view,
                            document_page=document_page, document_frame=document_frame,
                        )
                    except DesignPreviewUnavailable:
                        return {"path": None}
            result = {"path": str(target)}
            if row["ext"] == "fbx" and parameters.get("interactive") and not parameters.get("trash"):
                watched = self.asset(parameters) if row.get("fbx_references_pending") else row
                result["fbx_texture_paths"] = list(watched.get("fbx_texture_watch", {}))
            if row["ext"] == "idml" and parameters.get("interactive") and not parameters.get("trash"):
                watched = self.asset(parameters) if row.get("idml_references_pending") else row
                result["preview_resource_paths"] = list(watched.get("idml_resource_watch", {}))
            return result
        if method in {"thumbnail-focus", "quick-focus", "quick-nearby-focus"}:
            client = {
                "thumbnail-focus": service.gallery_client,
                "quick-focus": service.quick_client,
                "quick-nearby-focus": service.quick_nearby_client,
            }[method]
            service.backend.PREVIEWS.focus(client, parameters.get("ids", [])[:500])
            if method == "quick-focus":
                identifier = parameters.get("playback_id")
                service.playback_focus(client, [] if identifier is None else [identifier])
            return {}
        if method == "focus":
            identifiers = parameters.get("ids", [])[:500]
            service.thumbnail_focus(identifiers)
            service.information_focus(identifiers)
            service.playback_focus(service.preview_client, identifiers)
            return {"ok": True}
        if method == "workspace":
            if "state" in parameters:
                self.workspace.write(parameters["state"])
                return {"ok": True}
            preferences = self.workspace.read()
            if preferences:
                return preferences
            legacy = Workspace(self.directory).read()
            if legacy and self.workspace_name == "swiftui":
                from desktop.macos_workspace import migrate_workspace
                return migrate_workspace(legacy, service.backend.READER.catalog(self.directory))
            return legacy
        raise ValueError("不支持的请求")

    def connect_smb(self, parameters):
        if sys.platform != "darwin":
            raise ValueError("此连接方式需要 macOS")
        from desktop.native_smb import mac_smb, same_location, smb_address
        provider = mac_smb()
        interactive = parameters.get("interactive", True) is True
        identifier = parameters.get("root")
        if identifier is None:
            address = smb_address(parameters["address"])
            path, observed = provider.mount(address, interactive=interactive)
            scan = self.service.backend.start_catalog_scan({"path": str(path)}, smb=(address, observed))
            return {"path": str(path), "scan": scan}

        with self.service.backend.db() as database:
            root = database.execute("SELECT * FROM roots WHERE id=?", (identifier,)).fetchone()
        if root is None or not root["smb_address"] or not root["smb_location"]:
            raise ValueError("没有已保存的 SMB 连接")
        address, expected = smb_address(root["smb_address"]), smb_address(root["smb_location"])
        try:
            observed = provider.mount_location(root["path"])
        except (OSError, ValueError):
            observed = None
        if same_location(observed, expected):
            path = root["path"]
        else:
            path, observed = provider.mount(address, interactive=interactive, known_volume=expected.volume)
        if not same_location(observed, expected):
            raise ValueError("macOS 返回了不同的共享位置，已保留当前素材库。")
        self.service.rebind_smb(root, str(path), observed)
        self.dispatch("retry-root", {"path": str(path)})
        return {"path": str(path), "root": identifier}

    def watch_source(self, parameters):
        identifier, folder = parameters["root"], parameters.get("folder", "")
        if type(identifier) is not int or not isinstance(folder, str) or (
            folder and any(part in {"", ".", ".."} or "\\" in part for part in folder.split("/"))
        ):
            raise ValueError("素材库或文件夹无效")
        ids = parameters.get("ids", [])[:40]
        with self.service.backend.db() as db:
            root = db.execute("SELECT * FROM roots WHERE id=?", (identifier,)).fetchone()
            if root is None:
                return {}
            path = root["path"]
            rows = [dict(row) for row in db.execute(
                """SELECT * FROM files WHERE root=? AND missing=0
                   AND id IN (SELECT value FROM json_each(?))""", (identifier, json.dumps(ids)),
            )]
            linked_assets = [row for row in rows if row["ext"] in {"fbx", "gltf", "idml"}]
            if linked_assets:
                bind_project_previews(db, linked_assets, for_render=True)
        from desktop.native_smb import require_saved_share
        if self.availability.status(root) is not True:
            return {}
        require_saved_share(root)
        scope = (identifier, path, folder, parameters.get("recursive") is True)
        referenced = {relative: version for row in linked_assets for key in (
            "fbx_texture_watch", "gltf_resource_watch", "idml_resource_watch",
        ) for relative, version in row.get(key, {}).items()}
        directories = self.ordered_directories if self.ordered_directories is not None else (self.directory_rows or ())
        changed = self.source_monitor.probe(self.service.backend, scope, directories, rows,
                                            self.cancelled, linked_textures=referenced)
        if not changed or self.cancelled.is_set():
            return {}
        result = self.service.backend.refresh_catalog_entries(
            path, changed["entries"], changed["renames"], [row["path"] for row in rows],
        )
        return result if result is not None else {"busy": True}

    def mesh_frame(self, parameters):
        row = self.asset(parameters)
        if parameters.get("trash") or row["ext"] not in ANIMATED_MESH_FORMATS:
            raise ValueError("此素材没有模型动画预览")
        clip, offset, view = parameters.get("clip"), parameters.get("offset_ms"), parameters.get("mesh_view", 0)
        if (type(clip) is not int or not 0 <= clip < 2**32 or type(offset) is not int or offset < 0
                or type(view) is not int or not 0 <= view < MESH_VIEWS):
            raise ValueError("模型动画片段、时间或视角无效")
        service = self.service
        offline = bool(parameters.get("cached_only"))
        metadata = service.information(row, readable=not offline, interactive=True)
        duration = next((item["duration_ms"] for item in metadata.get("mesh_clips", metadata.get("fbx_clips", ()))
                         if item["id"] == clip), None)
        if duration is None:
            if offline:
                return {"path": None}
            raise ValueError("没有可读取的模型动画片段")
        offset = duration if offset >= duration else offset // 40 * 40
        media = service.media
        target = media.mesh_frame_path(row, clip, offset, view)
        if target.is_file():
            service.backend.cache_maintenance.touch(target.parent)
            return {"path": str(target), "offset_ms": offset}
        if offline:
            return {"path": None, "offset_ms": offset}
        queue = service.backend.PREVIEWS
        key = (str(target),)

        def render():
            def cancelled():
                return not queue.wanted(key)

            prepared = (service.backend.prepare_linked_poster(row, cancelled, mesh_view=view)
                        if row.get("fbx_references_pending") else row)
            return media.mesh_frame(prepared, clip, offset, view, cancelled)

        try:
            client = service.quick_client if parameters.get("quick") else service.preview_client
            target = queue.submit(key, row["id"], render, client=client, interactive=True, priority=0).result(timeout=45)
        except (service.backend.PreviewBusy, service.backend.MediaCancelled) as error:
            raise ServiceError(str(error), 429) from error
        return {"path": str(target), "offset_ms": offset}

    def close(self):
        self.cancelled.set()
        self.after_effects_renderer.close()
        self.illustrator_renderer.close()
        self.indesign_renderer.close()
        self.premiere_renderer.close()
        self.assistant.cancel()
        self.ai_queue.pause()
        self.organizer.cancel()
        self.grid_cache.close()
        self.service.stop()

    def include_page_posters(self, page, first):
        # 先结束索引读取，再在本机磁盘查找当前视口的成品。旁页和批量选择没有这项开销。
        start = max(0, first - page["offset"])
        stop = min(len(page["files"]), first + 40 - page["offset"])
        for index in range(start, stop):
            row = page["files"][index]
            if row["kind"] == "other":
                continue
            try:
                row["cached_poster"] = self.service.cached_poster_path(row)
            except OSError:
                continue

    def visible_poster_paths(self, assets):
        if not isinstance(assets, list) or len(assets) > 128:
            raise ValueError("一次最多读取 128 个缓存缩略图")
        versions = {asset["id"]: asset for asset in assets}
        if not versions:
            return {}
        # 用索引里的文件路径和版本定位本机缓存，无需打开原目录。
        slots = ",".join("?" for _ in versions)
        service = self.service
        with service.backend.db() as connection:
            rows = [dict(row) for row in connection.execute(
                f"SELECT id,path,kind,ext,size,modified,preview_identity FROM files WHERE missing=0 AND id IN ({slots})",
                tuple(versions),
            )]
            bind_project_previews(connection, rows)
        result = {}
        for row in rows:
            version = versions[row["id"]]
            if any(row[key] != version[key] for key in ("path", "size", "modified")) or (
                "preview_identity" in version and row["preview_identity"] != version["preview_identity"]
            ) or not matches_preview_revision(row, version):
                continue
            target = service.cached_poster_path(row)
            if target is not None:
                result[row["id"]] = target
        return result


def request_lines():
    if sys.platform == "win32":
        import _winapi
        import io
        import msvcrt
        from time import sleep

        handle = msvcrt.get_osfhandle(sys.stdin.fileno())
        if _winapi.GetFileType(handle) == _winapi.FILE_TYPE_PIPE:
            class PipeReader(io.RawIOBase):
                def readable(self):
                    return True

                def readinto(self, buffer):
                    # 等待管道读取完成时加载部分原生 DLL 会卡住。只读取已到达的字节。
                    try:
                        available, _ = _winapi.PeekNamedPipe(handle, 0)
                        while not available:
                            sleep(0.005)
                            available, _ = _winapi.PeekNamedPipe(handle, 0)
                        data, status = _winapi.ReadFile(handle, min(available, len(buffer)))
                    except BrokenPipeError:
                        return 0
                    if status not in (0, _winapi.ERROR_MORE_DATA, _winapi.ERROR_BROKEN_PIPE):
                        raise OSError(f"读取素材服务输入管道失败（{status}）")
                    buffer[:len(data)] = data
                    return len(data)

            with io.TextIOWrapper(io.BufferedReader(PipeReader()), encoding="utf-8") as stream:
                yield from stream
            return
    yield from sys.stdin


def main():
    # 素材任务已由预览队列并行安排。避免 NumPy 为每个逻辑核心预留 BLAS 工作区。
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--workspace", choices=("winui", "swiftui"), default="winui")
    options = parser.parse_args()
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    channel = sys.stdout
    # 第三方解码器和旧日志的输出不能混入 JSON 通道。
    sys.stdout = sys.stderr
    lock = threading.Lock()

    def write(value):
        with lock:
            channel.write(json.dumps(value, ensure_ascii=False) + "\n")
            channel.flush()

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=8)
    # 把常用解码器的 NumPy 初始化与索引服务初始化重叠。
    numpy_ready = executor.submit(import_module, "numpy") if sys.platform == "win32" else None
    bridge = Bridge(options.data_dir or data_directory(), workspace_name=options.workspace)
    if numpy_ready is not None:
        numpy_ready.result()
    write({"ready": True, "protocol": 1})

    def run(message):
        try:
            result = bridge.dispatch(message["method"], message.get("params", {}))
            write({"id": message["id"], "result": result})
        except Exception as error:
            write(
                {
                    "id": message["id"],
                    "error": str(error),
                    "status": error.status if isinstance(error, ServiceError) else 400,
                }
            )

    cached_posters = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    media_sources = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="media-source")
    stream_releases = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="stream-release")
    cache_slots = threading.BoundedSemaphore(2)

    def read_cached_posters(message):
        try:
            run(message)
        finally:
            cache_slots.release()

    try:
        for line in request_lines():
            message = json.loads(line)
            if message.get("method") == "shutdown":
                break
            # 本机缩略图查询独立于 NAS 读取和媒体解码请求。
            if message.get("method") in {
                "grid-cache-focus", "thumbnail-focus", "quick-focus", "quick-nearby-focus", "active-root-health",
                "playback-focus", "stream-status", "ai-status", "ai-cancel", "ai-job-pause",
                "assistant-cancel", "assistant-progress",
            }:
                # 这里只处理状态。目录探测在独立线程执行，无需排队等待解码任务。
                run(message)
            elif message.get("method") == "stream-release":
                # 清理旧视频分段不阻塞管道，也不占用新播放源的线程。
                stream_releases.submit(run, message)
            elif message.get("method") == "source" and message.get("params", {}).get("media_only") is True and (
                message["params"].get("warm_only") is not True
            ):
                # 当前片源优先进入独立队列，后台预读和工程渲染仍由普通队列处理。
                media_sources.submit(run, message)
            elif message.get("method") != "poster-cache":
                executor.submit(run, message)
            elif cache_slots.acquire(blocking=False):
                cached_posters.submit(read_cached_posters, message)
            else:
                write({"id": message["id"], "error": "本机缩略图缓存正在读取", "status": 429})
    finally:
        cached_posters.shutdown(wait=False, cancel_futures=True)
        media_sources.shutdown(wait=False, cancel_futures=True)
        stream_releases.shutdown(wait=False, cancel_futures=True)
        executor.shutdown(wait=False, cancel_futures=True)
        bridge.close()
        # 长轮询和关闭前的解码可能仍在运行，父进程负责超时终止整个进程树。


if __name__ == "__main__":
    main()

"""对接外部生图插件（astrbot_plugin_gemini_image_generation）的公开 API v1。

职责单一：把「海报提示词」变成「本地 PNG 路径」。
- resolve_service(context)：从 AstrBot 插件注册表取对方的服务实例（同步、廉价、不触网）
- generate(service, prompt, ...)：提交任务 → 等结果 → 落盘 → 返回本地路径

生命周期约定：对方服务被重载/卸载后旧实例永久关闭，因此**每次调用都重新从注册表
解析**，调用方不得缓存 service 实例。仅依赖标准库与 modules.constants（外联经
modules.netguard 出网守卫）；不 import astrbot，不 import genimage（模块间不互相依赖）。
"""

import logging
import os
import shutil
import time
import urllib.parse
from pathlib import Path

from .constants import CACHE_MIN_BYTES, USER_AGENT
from .netguard import NetGuardError, guarded_request

# 目标插件（AstrBot 插件名，即其 StarMetadata.name）
TARGET_PLUGIN = "astrbot_plugin_gemini_image_generation"
# 对方 v4.2.0+ 的跨插件服务标识：宿主按 author/plugin + service_id 注册/获取
SERVICE_PROVIDER = "piexian/astrbot_plugin_gemini_image_generation"
SERVICE_ID = "image-generation"
# 旧版（v4.1.x）公开的服务协议版本（只接受整数 1）
API_VERSION = 1
# 本插件在对方服务里的调用方标识（对方按 plugin_id 做任务隔离与权限校验）
PLUGIN_ID = "astrbot_plugin_oil_price"
PLUGIN_NAME = "油价插件"
# 竖版海报比例（等价历史实现的 864x1152）
ASPECT_RATIO = "3:4"
# 对方服务未就绪时，最多等待其就绪的秒数
READY_TIMEOUT = 10
# 下载生图结果时最多跟随的重定向跳数
_MAX_REDIRECTS = 3

_log = logging.getLogger(__name__)


class GenServiceError(RuntimeError):
    """生图插件调用失败（未安装/未启用/未就绪/队列满/任务失败/超时）。"""


# ---------- 服务解析 ----------


def service_available(context) -> bool:
    """同步、廉价：当前是否存在可用的生图服务（不等待、不调用提供方）。

    新 API（对方 v4.2.0+）：context.service.probe(provider, service_id)
    旧 API（v4.1.x）：插件注册表里已启用且 star_cls 有 get_service
    取不到时返回 False（调用方回退文字版）。
    """
    if context is None:
        return False
    registry = getattr(context, "service", None)
    probe = getattr(registry, "probe", None)
    if callable(probe):
        try:
            if probe(SERVICE_PROVIDER, SERVICE_ID):
                return True
        except Exception as e:
            _log.debug(f"[油价插件] 探测生图服务失败: {e}")
    return _resolve_legacy(context) is not None


async def resolve_service(context):
    """取生图服务句柄；取不到返回 None。

    优先走新 API（对方 v4.2.0+ 的 context.service.require），失败或宿主不支持时
    回退旧 API（v4.1.x 的 star_cls.get_service(api_version=1)）。
    返回的句柄其 submit/wait_task/cancel_task/wait_ready 都可用 await 调用。
    """
    if context is None:
        return None
    registry = getattr(context, "service", None)
    require = getattr(registry, "require", None)
    if callable(require):
        try:
            return await require(SERVICE_PROVIDER, SERVICE_ID, timeout=READY_TIMEOUT)
        except Exception as e:
            _log.info(f"[油价插件] 生图服务（新 API）暂不可用: {e}")
    return _resolve_legacy(context)


def _resolve_legacy(context):
    """旧 API（对方 v4.1.x）：从插件注册表取 API v1 服务实例；取不到返回 None。

    未安装 / 未激活 / 协议版本不符 / 取服务失败，均返回 None。
    """
    meta = _find_star_meta(context)
    if meta is None:
        return None
    if not getattr(meta, "activated", True):
        _log.info("[油价插件] 生图插件已安装但未启用，本插件只发文字版")
        return None
    star_cls = getattr(meta, "star_cls", None)
    get_service = getattr(star_cls, "get_service", None) if star_cls else None
    if not callable(get_service):
        return None
    try:
        service = get_service(api_version=API_VERSION)
    except Exception as e:
        _log.error(f"[油价插件] 获取生图插件服务失败（协议版本 {API_VERSION}）: {e}")
        return None
    return service


def _find_star_meta(context):
    """按插件名找 StarMetadata：优先 get_registered_star，兜底遍历已加载插件。"""
    getter = getattr(context, "get_registered_star", None)
    if callable(getter):
        try:
            meta = getter(TARGET_PLUGIN)
        except Exception as e:
            _log.warning(f"[油价插件] 读取生图插件注册信息失败: {e}")
            meta = None
        if meta is not None:
            return meta
    try:
        stars = context.get_all_stars() or []
    except Exception:
        stars = []
    for s in stars:
        if str(getattr(s, "name", "") or "") == TARGET_PLUGIN:
            return s
    return None


# ---------- 任务提交与等待 ----------


def _err_code(exc) -> str:
    """取对方稳定错误码（PluginServiceError.code）；非该类异常返回空串。"""
    return str(getattr(exc, "code", "") or "")


def _wrap_error(exc) -> GenServiceError:
    """把对方的 RuntimeError/PermissionError/TimeoutError 统一包成 GenServiceError。"""
    code = _err_code(exc)
    prefix = f"生图插件调用失败[{code}]" if code else "生图插件调用失败"
    return GenServiceError(f"{prefix}: {exc}")


async def _submit(service, prompt: str, *, umo) -> str:
    """提交生图任务，返回 task_id。

    对方服务尚未就绪（not_ready）时，等其就绪后**重试一次**；其余错误码
    （queue_full / rate_limited / not_configured / service_closed 等）直接失败，
    不做无限重试。

    供应商与模型由生图插件自行路由，本插件不传覆盖项。
    """
    kwargs = {
        "plugin_id": PLUGIN_ID,
        "plugin_name": PLUGIN_NAME,
        "prompt": prompt,
        "image_count": 1,
        "aspect_ratio": ASPECT_RATIO,
        "use_rate_limit": False,
        "umo": umo or None,
    }
    try:
        res = await service.submit(**kwargs)
    except Exception as e:
        if _err_code(e) != "not_ready":
            raise _wrap_error(e) from e
        _log.info("[油价插件] 生图插件未就绪，等待其就绪后重试一次")
        try:
            await service.wait_ready(timeout=READY_TIMEOUT)
        except Exception as e2:
            raise GenServiceError(f"生图插件未就绪: {e2}") from e2
        try:
            res = await service.submit(**kwargs)
        except Exception as e2:
            raise _wrap_error(e2) from e2
    task_id = str(res.get("task_id") or "") if isinstance(res, dict) else ""
    if not task_id:
        raise GenServiceError("生图插件未返回 task_id")
    return task_id


async def _cancel(service, task_id: str):
    """尽力取消未完成的任务（超时兜底，失败不外抛）。"""
    try:
        await service.cancel_task(task_id, plugin_id=PLUGIN_ID)
    except Exception as e:
        _log.warning(f"[油价插件] 取消生图任务失败（{task_id}）: {e}")


# ---------- 结果落盘 ----------


def _check_name(name: str) -> None:
    """输出文件名安全校验：拒绝空、绝对路径、含上级目录。"""
    if not name:
        raise GenServiceError("非法输出文件名: 空")
    p = Path(name)
    if p.is_absolute() or ".." in p.parts:
        raise GenServiceError(f"非法输出文件名: {name}")


def _finish_file(tmp: Path, out_dir: str, name: str) -> str:
    """校验落盘文件大小并原子替换为最终文件名，返回最终路径。"""
    try:
        size = tmp.stat().st_size
    except OSError as e:
        raise GenServiceError(f"生图结果落盘失败: {e}") from e
    if size < CACHE_MIN_BYTES:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise GenServiceError(f"生图结果过小（{size} 字节），疑似坏图")
    path = Path(out_dir) / name
    os.replace(tmp, path)
    return str(path)


def _copy_result(src: str, out_dir: str, name: str) -> str:
    """把对方给出的本地图片复制到输出目录（先写 .tmp 再原子替换）。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / (name + ".tmp")
    try:
        shutil.copyfile(src, tmp)
    except OSError as e:
        raise GenServiceError(f"复制生图结果失败: {e}") from e
    return _finish_file(tmp, out_dir, name)


def _download_result(url: str, out_dir: str, name: str, timeout: float) -> str:
    """下载对方给出的图片 URL 并落盘（出网经 netguard 守卫：仅 https、公网 IP）。"""
    current = str(url or "")
    if not current:
        raise GenServiceError("生图结果缺少图片地址")
    for _ in range(_MAX_REDIRECTS):
        parts = urllib.parse.urlsplit(current)
        if parts.scheme != "https" or not parts.hostname:
            raise GenServiceError(f"生图结果地址仅允许 https: {current}")
        req_path = parts.path or "/"
        if parts.query:
            req_path += "?" + parts.query
        resp_headers = {}
        try:
            status, raw = guarded_request(
                parts.hostname,
                "GET",
                req_path,
                timeout=timeout,
                headers={"Host": parts.hostname, "User-Agent": USER_AGENT},
                resp_headers=resp_headers,
            )
        except NetGuardError as e:
            raise GenServiceError(f"出网守卫拒绝: {e}") from e
        except Exception as e:
            raise GenServiceError(f"生图结果下载失败: {e}") from e
        if status in (301, 302, 303, 307, 308):
            loc = resp_headers.get("location") or ""
            if not loc:
                raise GenServiceError("生图结果重定向缺少 Location")
            current = urllib.parse.urljoin(current, loc)
            continue
        if status != 200:
            raise GenServiceError(f"生图结果下载失败: HTTP {status}")
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        tmp = out / (name + ".tmp")
        tmp.write_bytes(raw)
        return _finish_file(tmp, out_dir, name)
    raise GenServiceError("生图结果下载重定向次数过多")


def _extract_image(record: dict, out_dir: str, name: str, timeout: float) -> str:
    """从任务记录取图并落盘：优先 image_paths（本地文件），其次 image_urls（下载）。"""
    paths = record.get("image_paths") or []
    if isinstance(paths, str):
        paths = [paths]
    for p in paths:
        p = str(p or "").strip()
        if p and os.path.isfile(p):
            return _copy_result(p, out_dir, name)
    urls = record.get("image_urls") or []
    if isinstance(urls, str):
        urls = [urls]
    for u in urls:
        u = str(u or "").strip()
        if u:
            return _download_result(u, out_dir, name, timeout)
    raise GenServiceError("生图任务未返回图片")


# ---------- 对外主入口 ----------


async def generate(
    service,
    prompt: str,
    *,
    out_dir: str,
    name: str,
    timeout: float = 180,
    umo: str = None,
) -> str:
    """提交一次生图任务并等结果，返回落盘后的本地 PNG 路径；失败抛 GenServiceError。

    成功判定：任务状态为 succeeded / partial_success 且确实取到图；
    其余状态（failed / interrupted / 队列中即超时）一律视为失败。

    供应商与模型由生图插件自行路由，本插件不覆盖、不传这两个参数。
    """
    if service is None:
        raise GenServiceError("未检测到生图插件（astrbot_plugin_gemini_image_generation）")
    _check_name(name)
    body = str(prompt or "").strip()
    if not body:
        raise GenServiceError("提示词为空，无法生成图片")

    started = time.time()
    task_id = await _submit(service, body, umo=umo)
    try:
        record = await service.wait_task(task_id, plugin_id=PLUGIN_ID, timeout=timeout)
    except TimeoutError as e:
        await _cancel(service, task_id)
        raise GenServiceError(f"生图任务超时（{timeout}s）: {e}") from e
    except Exception as e:
        raise _wrap_error(e) from e
    record = record if isinstance(record, dict) else {}
    status = str(record.get("status") or "")
    if status not in ("succeeded", "partial_success"):
        err = record.get("error") or record.get("callback_status") or "无错误详情"
        raise GenServiceError(f"生图任务未成功（状态 {status or '未知'}）：{err}")

    path = _extract_image(record, out_dir, name, timeout)
    # 对方任务记录顶层没有 provider/model 字段（实测确认），取不到只会打印 -
    # 误导排查，故只记 task_id / 状态 / 耗时三项（oil_1012）
    _log.info(
        f"[油价插件] 生图完成 task_id={task_id} 状态={status} "
        f"耗时={time.time() - started:.1f}s"
    )
    return path

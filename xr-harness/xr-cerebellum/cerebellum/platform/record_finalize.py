"""低优先级子进程：回放包的重量级收尾（MP4 编码 + 去重删 JPEG + native 索引）。

为什么是独立子进程（事故 brain-8966b69c → brain-d514eff0）：
``_recording_finish`` 跑在 run 线程里、且发生在 ``_run_lock`` 释放**之后**，与下一
个 run 的 motion_loop / VLA websocket / 相机采集完全并发。原来 MP4 软编码（cv2
avc1，~4000 帧 1280×720/640×480×3 路）直接在平台进程内同步执行，把上一个 run
的收尾（19:33:27–19:36:09）整段压在下一个 run 上——下一 run 的 cycle 从 ~2.3s 拉
到 ~5s、VLA 往返 150–300ms 飙到 1–1.6s、相机 capture 10–30ms 涨到 30–160ms，机械
臂走走停停。把编码挪到 ``nice(10)`` 的子进程后，活动 run 的常规定优先级线程在调
度器上优先于编码，编码只吃剩下的 CPU，卡顿消失；收尾墙钟不变。

2026-09-11 补第二刀：**反复快速起停**（跑 1s → 终止 → 再跑）会叠出多个收尾子进程
（现场 3 个同时编码 + 4GB 级 IO），nice(10) 也压不住——活动 run 的 160Hz 位姿发布
被挤掉帧，机械臂再次走走停停（`superseded` 1–3 → 85–108）。现在：
1. **串行闸**：flock 保证同一时刻只有一个收尾在跑，其余排队（最多等 900s，超时也照跑）；
2. **压得更低**：nice 19 + `ionice -c3`（idle IO 类），CPU 与磁盘都不跟活动 run 抢。

2026-09-11 补第三刀（前两刀都没治住，实测定位到真正的触发器）：以「上一包
manifest 落盘」为界，**下一轮 run 早于上一包收尾启动的 8 次全部退化**（首 cycle
superseded 76–118、capture_ms 54–280ms），而空闲 ≥300s 起跑的 13 次干净
（1–17、23–40ms）。串行闸挡不住「编码与活动 run 在时间上重叠」，所以：
3. **让路门**：平台侧 spawn 前先等空闲窗（`recordings._wait_for_finalize_window`
   由 server 注入的 `_launch_idle_s` 判定），本进程只在窗外不启动；
4. **线程数压到 1**：x264 默认按核数开线程（现场实测 1.4–2.8 核），
   `cv2.setNumThreads(1)` + `OMP_NUM_THREADS=1` 把最坏占用压到 ~1 核。
5. nice 由 15 提到 19：门外已经让路，门内再低一档也无妨。
6. **门内放开多核**（2026-09-12「把多核发挥出来」）：空闲窗里不绑核 + 三路并行。
   现场 run-fafc5b03c71d（72s 任务 / 2020 样本）：串行三路编了 285s，其中 front
   （1280x720）154s、left/right 各 ~58s——单核 SCHED_IDLE 下 6060 帧 = 21 帧/s，
   而旁边 10 颗核在空转。门已经保证「开跑时平台静默 ≥25s」，编码期间真来 run 又
   有第 4 条的整进程 SIGSTOP 兜底，所以门内不必再自律到一颗核：改为三路各一线程
   并行 + 不绑核（每路 x264 线程数仍由 cv2.setNumThreads 限定）。门外保持绑单核 +
   串行 + 1 线程——那才是「让路」要保护的场景。

子进程只 import recordings 的三个纯函数（``_make_recording_videos`` /
``_strip_encoded_camera_jpegs`` / ``_write_native_episode``），它们只读已经拷进包
的 frames/ 目录，不再触碰 motion 的回放缓冲——帧样本在冻结时已随包拷贝（见
_recordings_freeze），下一 run 的异步清除不会再竞态丢帧。

调用形态：``python record_finalize.py <job.json> <result.json>``
job.json: {package_dir, samples, task_id, instruction, started_ms, ended_ms,
           native_recording, record_video}
result.json: {videos, native_episode, error}
退出码 0 = 成功；非 0 = 失败（父进程回退到旧的内联编码路径兜底）。
"""
from __future__ import annotations

import json
import os
import sys


# 收尾串行闸：同一时刻只允许一个收尾编码在跑。反复「起跑 → 1s 终止 → 再起跑」
# 会把 N 个收尾子进程叠在一起（2026-09-11 现场：3 个编码同时在跑，活动 run 的
# 160Hz 位姿发布被挤掉帧，机械臂走走停停、superseded 从 1-3 飙到 85-108）。
_LOCK_NAME = ".finalize.lock"
_LOCK_WAIT_S = float(os.environ.get("CEREBELLUM_FINALIZE_LOCK_WAIT_S", "900"))


def _sched_idle_enabled() -> bool:
    """是否把收尾进程退到 SCHED_IDLE（默认**关**，2026-09-15 用户定调）。

    为什么改默认：SCHED_IDLE 的语义是「任何常规任务想跑就立刻让出」。在常驻
    load 20+ 的机床上，收尾因此长期拿不到 CPU——2026-09-15 现场 manifest 实测
    单次收尾 duration_s 4022~4490（active 3822~3913s），一次编码 40~75 分钟。
    变慢本身不致命，致命的是：收尾拖得越久，下一批 run 的收尾越容易在 flock
    超时后并排开编 → 19 个子进程、单进程 RSS 1.4GB、宿主 swap 100%。
    现在常态只 nice19 + ionice idle（足够让路，又不会被完全饿死）；确实需要
    「编码绝不吃活动 run 的核」时把 CEREBELLUM_FINALIZE_SCHED_IDLE=1 打开，
    活动 run 期间的整进程 SIGSTOP（recordings._FinalizeYielder）仍是第二道保险。
    """
    return str(os.environ.get("CEREBELLUM_FINALIZE_SCHED_IDLE", "0")
               ).strip().lower() not in ("", "0", "false", "no", "off")


def _renice() -> str:
    """把本进程降成低优先级并压低 IO（best-effort），返回实际策略名供 manifest 对账。

    默认 nice19 + ionice idle；CEREBELLUM_FINALIZE_SCHED_IDLE=1 时再退到
    SCHED_IDLE（见 _sched_idle_enabled 的现场依据）。拿不到任何降级机制就退回
    普通调度——行为不劣于从前。
    """
    policy = "nice19"
    if _sched_idle_enabled():
        try:
            os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))
            policy = "idle"
        except (AttributeError, OSError):
            pass
    try:
        os.nice(19)
    except (AttributeError, OSError):
        pass
    try:
        import subprocess
        subprocess.run(
            ["ionice", "-c3", "-p", str(os.getpid())],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            check=False,
        )
    except Exception:  # noqa: BLE001 - ionice 不存在/无权限都无所谓
        pass
    return policy


def _limit_threads() -> int:
    """把本进程的编码线程数压到 1（默认；CEREBELLUM_FINALIZE_THREADS 可调）。

    OpenCV 的 FFMPEG writer 与 x264 默认按机器核数开线程：实测本机收尾子进程
    峰值 1.4–2.8 核，正好是「11 核机器上再叠 2–3 核需求」的最后一根稻草。
    单线程编码拉长收尾墙钟，给主任务和桌面应用留出 CPU。"""
    wanted = max(1, int(os.environ.get("CEREBELLUM_FINALIZE_THREADS", "1")))
    os.environ.setdefault("OMP_NUM_THREADS", str(wanted))
    os.environ.setdefault("OPENCV_FOR_THREADS_NUM", str(wanted))
    try:
        import cv2
        cv2.setNumThreads(wanted)
    except Exception:  # noqa: BLE001 - 没有 cv2 时走内联兜底路径，无需设置
        pass
    return wanted


def _parse_cpuset(raw: str) -> set[int] | None:
    """解析 "10" / "2-9" / "0,2-11" 三种写法，返回 CPU 集合（空/非法 = None）。"""
    cpus: set[int] = set()
    for chunk in str(raw or "").replace(" ", "").split(","):
        if not chunk:
            continue
        if "-" in chunk:
            low, _, high = chunk.partition("-")
            try:
                start, stop = int(low), int(high)
            except ValueError:
                return None
            if start > stop:
                return None
            cpus.update(range(start, stop + 1))
        else:
            try:
                cpus.add(int(chunk))
            except ValueError:
                return None
    return cpus or None


def _apply_cpuset() -> str | None:
    """把本进程钉到 CEREBELLUM_FINALIZE_CPUSET 指定的核上（空 = 不钉，吃容器 mask）。

    为什么需要它：x264 自己开帧级线程，cv2.setNumThreads 管不住——现场实测收尾
    进程 1.4–2.8 核。让路门拿不到空闲窗时（超时/排队过深）单靠线程数压不住，
    绑核才是硬上限。2026-09-12 起支持多核写法（"10" / "2-9" / "0,2-11"）：门外
    仍钉一颗，门内（空闲窗档）默认不钉——门已经保证开始编码时平台静默，编码期间
    又来 run 由 SIGSTOP 兜底，再钉一颗只是让其余核空转。返回值是规范化字符串
    （单核 "10"、多核 "0,2,3,..."），供 manifest 对账；取不到（无权限/核数不够/
    写法非法）就静默放弃，退回不绑核，绝不因此让收尾失败。"""
    raw = str(os.environ.get("CEREBELLUM_FINALIZE_CPUSET", "") or "").strip()
    if not raw:
        return None
    cpus = _parse_cpuset(raw)
    if not cpus:
        return None
    try:
        os.sched_setaffinity(0, cpus)
    except (AttributeError, OSError):
        return None
    if len(cpus) == 1:
        return str(next(iter(cpus)))
    return ",".join(str(cpu) for cpu in sorted(cpus))


def _apply_memory_cap() -> str | None:
    """把本进程地址空间钉到 CEREBELLUM_FINALIZE_MEM_LIMIT_MB（默认 4096MB）。

    为什么需要它（2026-09-15 factory 三机事故补的第三道闸）：单飞闸（flock
    defer + 父进程信号量=1）挡住了「多个收尾并排开编」，挡不住「一个收尾
    自己膨胀」——现场单进程 RSS 峰值 1.4~1.7GB（长 run × 三路 JPEG 缓冲 +
    standard_bag 全量消息堆），一旦某类异常 run 让缓冲翻倍，没有第二道闸。
    上限按「正常峰值 ×2.4」取 4GB：正常收尾永远摸不到；摸到即失控，宁可让
    本进程 MemoryError 失败退出（父进程对资源型死亡不回退内联，见
    recordings._child_death_is_resource_exhaustion），也绝不让它把宿主推向
    全局 OOM——2026-09-15 14449 的整机假死就是这么来的。

    用 RLIMIT_AS（内核硬闸）而非 RSS 轮询自杀；glibc malloc arena / cv2 的
    地址空间预留按 ~1.5×RSS 估，4GB 容得下正常峰值。ffmpeg/VAAPI 是外部
    子进程不受影响。取不到（无权限/不支持）就静默放弃，绝不因此让收尾失败。
    返回规范化字符串供 manifest 对账。"""
    raw = str(os.environ.get("CEREBELLUM_FINALIZE_MEM_LIMIT_MB", "4096")
              or "").strip()
    if not raw or raw.lower() in ("0", "off", "none", "false"):
        return None
    try:
        mb = float(raw)
    except ValueError:
        return None
    if mb <= 0:
        return None
    limit_bytes = int(mb * 1024 * 1024)
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        # 只压软限、硬限原样保留：硬限一旦压低进程内不可再升（无特权时不可逆），
        # 收尾子进程本就随任务生灭，没必要动硬限；软限已是内核强制的硬闸。
        resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, hard))
    except (ImportError, AttributeError, OSError, ValueError):
        return None
    return f"{int(mb)}mb"


def _chunk_plan() -> int:
    """每路相机切几段并行编（CEREBELLUM_FINALIZE_CHUNKS；0/未设 = 按核数自动）。

    为什么切段（2026-09-12 二段提速）：单条编码链 = JPEG 解码 4.8ms + x264 5.7ms
    的串行，实测 95 fps，加线程数几乎没用；6060 帧 × 10.5ms = 63.6 CPU 秒，而
    三路并行只用了 3 颗核。按核数切段把剩下的核吃上。

    自动档 = 可用核数 // 相机路数（本机 11 // 3 = 3 段/路 = 9 条链），钳到 [1,6]；
    门外（串行档）恒为 1——那档要的是「最坏干扰 ~1 核」，不是速度。"""
    if not _parallel_cameras():
        return 1
    raw = str(os.environ.get("CEREBELLUM_FINALIZE_CHUNKS", "0") or "").strip()
    try:
        wanted = int(raw)
    except ValueError:
        wanted = 0
    if wanted > 0:
        return max(1, min(8, wanted))
    try:
        cpus = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        cpus = os.cpu_count() or 2
    return max(1, min(6, cpus // max(1, 3)))


def _parallel_cameras() -> bool:
    """空闲窗档是否三路并行编码（CEREBELLUM_FINALIZE_PARALLEL_CAMERAS）。

    由父进程按门的结果置位：门内（平台静默 ≥25s）才给 1，门外一律 0 = 串行 +
    绑单核。本进程只读，不自己判断。"""
    raw = str(os.environ.get("CEREBELLUM_FINALIZE_PARALLEL_CAMERAS", "0")
              or "").strip().lower()
    return raw not in ("", "0", "false", "no", "off")


def _acquire_finalize_slot(package_dir: str) -> tuple[object | None, bool]:
    """拿到收尾串行闸（flock）；拿不到就等，等到超时也照跑（收尾绝不许丢）。

    返回 (锁句柄, 是否真的拿到)。进程退出/句柄关闭即自动释放。锁文件放包目录的
    父目录（$DATA/task_packages/.finalize.lock），随数据卷持久、跨 run 可见。
    """
    import file_lock
    import time

    lock_path = os.path.join(
        os.path.dirname(os.path.abspath(package_dir)), _LOCK_NAME)
    try:
        handle = open(lock_path, "a+", encoding="utf-8")
    except OSError:
        return None, False  # 开不了锁文件：宁可叠，也不许收尾不做
    deadline = time.monotonic() + max(0.0, _LOCK_WAIT_S)
    while True:
        try:
            file_lock.flock(handle.fileno(), file_lock.LOCK_EX | file_lock.LOCK_NB)
            return handle, True
        except OSError:
            if time.monotonic() >= deadline:
                return handle, False  # 超时：直接跑，保证收尾有结果
            time.sleep(0.5)


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        return 2
    sched_policy = _renice()
    mem_cap = _apply_memory_cap()
    job_path, result_path = argv[1], argv[2]
    try:
        with open(job_path, encoding="utf-8") as handle:
            job = json.load(handle)
    except (OSError, ValueError) as exc:
        return _fail(result_path, f"job read: {type(exc).__name__}: {exc}")

    package_dir = job["package_dir"]
    samples = job.get("samples") or []
    videos: dict = {}
    native_episode = None
    standard_bag_meta = None
    # 串行闸：反复快速起停时把并发的收尾编码排成一队，别一起抢活动 run 的 CPU/IO。
    # 必须排在 import recordings / _limit_threads / _apply_cpuset 之前
    # （2026-09-11 四测，2026-09-15 收紧）：锁是在子进程里抢的，反复快起快停会
    # 同时拉起多个收尾子进程；只有「拿到锁才 import + 才编码」才能让等待者保持
    # 一个裸解释器。2026-09-15 现场：backlog 跳门 + flock 超时照跑，19 个收尾进程
    # 单进程 RSS 1.4GB → 宿主 15GB 内存耗尽、swap 100%、Chrome SIGTRAP 整页退出。
    slot, slot_acquired = _acquire_finalize_slot(package_dir)
    if slot is not None and not slot_acquired:
        # 拿到锁文件但等满预算仍被占：**不编码**，交回父进程排队重试。
        # 旧行为「超时也照跑」正是 2026-09-15 并排开编、内存爆炸的入口。
        try:
            slot.close()
        except OSError:
            pass
        return _defer(result_path, "finalize slot busy; deferred")

    # A fresh interpreter does not inherit client._paths sys.path additions.
    # Checkout launches need the sibling SDK; installed images resolve their
    # installed package normally when this source directory is absent.
    sdk_source = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "robot", "src"))
    if os.path.isdir(sdk_source) and sdk_source not in sys.path:
        sys.path.insert(0, sdk_source)
    # 本脚本与 recordings.py 同目录，脚本路径即 sys.path[0]。
    try:
        import recordings  # noqa: E402
    except Exception as exc:  # noqa: BLE001
        try:
            slot.close()
        except OSError:
            pass
        return _fail(result_path, f"recordings import: {type(exc).__name__}: {exc}")

    threads = _limit_threads()
    cpuset = _apply_cpuset()
    parallel = _parallel_cameras()
    chunks = _chunk_plan()
    # defer 档（CEREBELLUM_RECORD_VIDEO_MODE=defer，见 recordings._record_video_mode）：
    # 不本地转码。native 索引与标准 bag 照常产出；源 JPEG 留给回看页逐帧读——
    # 下文 _strip_encoded_camera_jpegs(package_dir, {}) 对空 videos 是 no-op。
    skip_encode = bool(job.get("skip_encode"))
    # 录制空窗口剪集（record_skip）：父进程已按「样本头戳 ∈ 剪集」丢好帧并
    # 算好段内实测 fps（直接拿剪后样本测会把空窗时长摊进帧率——慢动作），
    # 这里只按下发的名单/帧率编码；键缺位 = 无剪（旧 job 形状直走原路径），
    # 显式空名单 = 录制时已剪掉全部视频窗口。
    # ``[]`` is meaningful: record_skip may remove every video sample.  Using
    # ``or samples`` here silently restored the skipped pause/wait window and
    # made the package look recorded again.  The parent only omits this key for
    # the legacy no-skip path, so preserve an explicit empty list.
    video_samples = (job["video_samples"]
                     if "video_samples" in job else samples)
    video_fps = job.get("video_fps")
    try:
        if job.get("prepare_source_previews", True):
            from recording_archive import prepare_source_previews
            prepare_source_previews(package_dir, samples)
        videos = {}
        if not skip_encode:
            videos = recordings._make_recording_videos(
                package_dir, video_samples, parallel=parallel, chunks=chunks,
                fps_override=video_fps)
        if job.get("native_recording") and job.get("record_video"):
            native_episode = recordings._write_native_episode(
                package_dir,
                job["task_id"],
                job.get("instruction", ""),
                int(job.get("started_ms") or 0),
                int(job.get("ended_ms") or 0),
                samples,
                videos,
            )
        # 标准 bag 导出（infra/rosbag-parse 契约）必须在 JPEG 去重之前：
        # bag 里的 CompressedImage 主源就是 frames/ 下那份源 JPEG。
        bag_ctx = {"task_id": job["task_id"],
                   "instruction": job.get("instruction", ""),
                   "started_ms": int(job.get("started_ms") or 0),
                   "record_video": job.get("record_video"),
                   "recording_mode": job.get("recording_mode"),
                   "standard_bag_done": job.get("standard_bag_done"),
                   "defer_standard_bag": job.get("defer_standard_bag")}
        bag_ctx.update(job.get("metadata") or {})
        standard_bag_meta = recordings._build_standard_bag_if_enabled(
            package_dir, samples, bag_ctx,
            int(job.get("ended_ms") or 0) or None)
        if not job.get("recording_mode") and not job.get("defer_standard_bag"):
            recordings._strip_encoded_camera_jpegs(package_dir, videos)
    except Exception as exc:  # noqa: BLE001
        return _fail(result_path, f"finalize: {type(exc).__name__}: {exc}")
    finally:
        if slot is not None:
            try:
                slot.close()
            except OSError:
                pass

    try:
        with open(result_path, "w", encoding="utf-8") as handle:
            json.dump(
                {"videos": videos, "native_episode": native_episode,
                 "standard_bag": standard_bag_meta,
                  "skip_encode": skip_encode,
                 "error": "", "threads": threads, "cpuset": cpuset,
                 "parallel": parallel, "chunks": chunks, "sched": sched_policy,
                 "mem_limit": mem_cap,
                 "peak_rss_kb": _peak_rss_kb(), "deferred": False},
                handle,
            )
    except OSError as exc:
        return _fail(result_path, f"result write: {type(exc).__name__}: {exc}")
    return 0


def _peak_rss_kb() -> int | None:
    """本进程峰值常驻内存（VmHWM），落 result 供 manifest/监控对账。

    2026-09-15 现场单收尾进程实测 1.4GB RSS；并排 19 个就是内存耗尽的直接
    算据。父进程把它抄进 finalize_timeline，事后一眼能算「这批收尾一共要多少
    内存」。读不到就 None——记账失败绝不影响收尾。"""
    try:
        with open("/proc/self/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _defer(result_path: str, message: str) -> int:
    """本次不编码：写 deferred 结果并退出码 3，交回父进程排队重试。

    与 _fail 的区别是语义：defer 是「现在不该编」，不是「编坏了」。父进程据此
    重试而不是回退到会撑爆内存的内联编码。"""
    try:
        with open(result_path, "w", encoding="utf-8") as handle:
            json.dump({"videos": {}, "native_episode": None, "error": message,
                       "deferred": True}, handle)
    except OSError:
        pass
    return 3


def _fail(result_path: str, message: str) -> int:
    try:
        with open(result_path, "w", encoding="utf-8") as handle:
            json.dump({"videos": {}, "native_episode": None, "error": message,
                       "deferred": False},
                      handle)
    except OSError:
        pass
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))

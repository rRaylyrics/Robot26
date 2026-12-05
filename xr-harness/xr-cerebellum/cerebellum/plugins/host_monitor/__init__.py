"""host_monitor 插件包：XR Harness 自带系统监视（零厂商依赖）。

实现分布在：
  collector.py —— 1Hz 采样线程 + 环形缓冲 + jsonl 落盘 + 事故归因（原 platform/sysmon.py）
  probes.py    —— 借鉴厂商思路自己实现的磁盘/网络/频率/降频/NVMe 补充探针
  plugin.py    —— 插件入口 create()，把 collector 暴露成插件生命周期
"""

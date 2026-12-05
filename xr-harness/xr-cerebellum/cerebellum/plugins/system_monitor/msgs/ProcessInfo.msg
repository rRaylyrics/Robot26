uint32 pid
string cmdline               # /proc/[pid]/cmdline 完整命令行
float32 cpu_percent          # 采样窗口内 CPU 占用(可 >100 表示多核)
float32 memory_percent       # 占系统总内存百分比
uint64 memory_rss_mb

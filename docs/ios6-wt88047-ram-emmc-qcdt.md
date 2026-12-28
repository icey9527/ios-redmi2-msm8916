# iOS 6.1.3 移植红米 2：RAM / eMMC 分区 / QCDT / board-id

子任务 3/5 的结论与参数。参照系：`icey9527/iOS-Surnia`（Moto E 2015 LTE，
MSM8916，1 GiB，iOS 6.1.3 已在真机跑通，`debug/ios6`）与本仓库
`debug/ios6`（红米 2，iOS 16 已跑通）+ `port-workspace` 分支的实测记录
（`board/hw-facts.md`、`board/dtb_0_msm8916.dtb`、`CHECKPOINT.md`）。
配套工具：`tools/ios6_wt88047_board.py`（纯 host 解析，不碰手机），
测试 `tests/test_ios6_wt88047_board.py`。

先说清一个命名问题：任务写的是 wt88047，本仓库实测机是 wt86047
（2014813，2 GiB/16 GiB 增强版）。但它的 stock DTB 里
`compatible = qcom,msm8916-qrd-wt88047`，即 wt86047 是 wt88047 家族里
的一个 board 变体；1 GiB/8 GiB 的 wt88047 与它共用同一套 DTB/QCDT
机制，差别只在 RAM 容量、eMMC 容量和 board-id subtype。所以下面的
参数对两种内存版本都写了，真机到底是哪一台必须先侦察（文末清单），
不要默认。

## 参数差异表

| 项 | surnia（iOS 6 已验证） | 红米 2（本仓库实测） | iOS 6 适配决定 |
|---|---|---|---|
| RAM | 1 GiB @ `0x80000000`，LK 报两条 512 MiB bank（`0x80000000`、`0xA0000000`），memmap 合并相邻 bank | 1 GiB（wt88047）或 2 GiB（wt86047）@ `0x80000000`；stock DTB `/memory reg = <0 0 0 0>`，由 LK 按 SMEM RAM 分区表填，bank 划分未知 | 不写死 bank；shim 继续吃 LK 填好的 `/memory`。`DRAM_END=0xC0000000` 的硬编码在 2 GiB 机上会把 r2/DTB 检查截断到 1 GiB 以下——DTB 若被 LK 放在 `0xC0000000` 以上会被误判，需改成按 `/memory` 实际范围判断 |
| 内核窗口 | `physBase=0xA0000000`，`memSize=510 MiB`，pram 1 MiB @ `0xBFE00000`，plog 1 MiB @ `0xBFF00000`，正好顶到 `0xC0000000` | 同 SoC，窗口上方无固定 carve-out（见下） | **1 GiB 与 2 GiB 都用同一窗口**。510 MiB = 窗口跨度 512 MiB（`0xA0000000`–`0xC0000000`）减 pram 1 MiB 减 plog 1 MiB；入口 identity section 须在线性窗口之外另行约束 memSize，2 GiB 沿用同窗口是策略，不是已证明的上限；2 GiB 多出的 1 GiB（`0xC0000000` 以上）先不用；**不是已确认的 RAM disk/GPU 池**——LK fastboot scratch、动态 CMA 放置、shim payload 均未实测 |
| 窗口内保留洞 | `0xAEFF1000-0xAF080000`（tzlog/wdog_cpuctx/memreserve），靠 holeskip hook 让内核跳过 | stock DTB 里**没有**这个洞 | 若真机 LK 填的 DTB 也没有，holeskip 不是必需；若出现 intruder，只有把实测 carve-out 传进工具才会报错——CLI 的 `ram-plan` 只查静态 profile 算术（wt86047 carve-out + 连续 RAM 假设），不是对真机的测量，零退出不等于这台 1 GiB 机已验证。surnia 洞本身也只在 holeskip hook 确认激活时才放行 |
| 固定 carve-out | splash `0x83000000`；tz-apps `0x86000000`、smem `0x86300000`、hyp `0x86400000`、tz `0x86500000`、mpss `0x86800000+0x5500000` | splash `0x83000000+20 MiB`；external_image `0x86000000+8 MiB`；modem_adsp `0x86800000+86 MiB`（比 surnia 多 1 MiB）；peripheral `0x8BE00000+6 MiB`；pstore `0x8C400000+1 MiB`，全部在 `0x8C500000` 以下 | 全部落在内核窗口之下，低区空闲（扣 carve-out 后）：`0x80000000+48 MiB`、`0x84400000+28 MiB`、`0x8C500000+315 MiB`（shim/DTB/payload 还要再扣）。surnia GPU 池用 `0x90000000-0xA0000000`；红米 2 低区只是扣固定 carve-out 后空，未扣动态 CMA 池（venus_qseecom limit `0x90000000` 等 Linux 放置）、fastboot scratch、shim payload，**不可直接作 GPU 池** |
| 动态池（base=0） | secure/audio 等 CMA 池，fdt.c 计 `ndynamic` 不算 busy | mba 2 MiB、secure 109 MiB、venus_qseecom 18 MiB（limit `0x90000000`）、audio ~3 MiB | 同 surnia 处理：Linux 启动时才放置，shim 阶段无人占用，不算 busy |
| boot.img 头 | base `0x80000000`，kernel `0x80008000`，ramdisk 头里写别处但 LK 强制 `0x82000000`，tags 头里 `0x80000100` 但 LK 强制 `0x81E00000`，page 2048 | base `0x80000000`，kernel `0x80008000`，ramdisk `0x82000000`（offset `0x2000000`），tags `0x80000100`，page 2048，dt_size `0xC6000` | kernel/ramdisk/page 直接沿用（注意本仓库 `mkbootimg.py` 的 ramdisk_offset 默认是 `0x01000000`，不是 profile 的 `0x2000000`，打包时必须显式指定）；payload 必须在 splash `0x83000000` 以下结束（ramdisk 窗口只有 16 MiB），大 payload 走 kernel slot 偏移 `0x100000` 的 surnia 办法。tags 是否被小米 LK 强制到 `0x81E00000` 未知——shim 只信 r2 传的 DTB 指针，不信 tags_addr |
| QCDT | `surnia_bootimg.py pack` 原样保留 stock QCDT（或 zImage 尾部 appended DTB），只换 kernel+ramdisk，LK 用同一套 board 匹配选 DTB | stock boot.img 尾部 QCDT v2，dt_size `0xC6000`，3 个 DTB（下表）；`extract-qcdt.py` 抽出、`mkbootimg.py --dt` 写 dt_size 并页对齐追加、`inject-qcdt.py` 等长替换（lk2nd spin-table 版） | **原样保留 stock QCDT 是默认路线**，不要自己生成。`qcdt-build` 只在改过 DTB 且原表不可用时按 dtbTool 方式（msm-id × board-id 对的笛卡尔积）重建；重复 key 直接报错。dt_size 必须非 0 且 2048 对齐，否则 LK 回 `dtb not found` / `incomplete or not signed` |
| board-id | shim 只打印第一对（`dt_parse` 把 msm-id/board-id 拍平取前 4 个 cell） | 见下表；每对是 `(variant, subtype)`，msm-id 每对是 `(id, soc_rev)` | surnia 的拍平解析在红米 2 上会截断三对 board-id（6 个 cell 只剩 4 个），且把 subtype 当成第二个 variant。适配：按对解析（工具已做），shim 侧 `dt_info` 需扩到至少 3 对 board-id / 4 对 msm-id。匹配本身是 LK 的事，shim 只报告选中的那棵 |
| eMMC 控制器 | SDHC1 core `0x07824000` / hc `0x07824900`，microSD SDHC2 `0x07864000`/`0x07864900` | 完全相同地址（DTB 实测，eMMC 8-bit nonremovable，SD 4-bit） | `sdblk.c`/`sdhc.c` 地址不用改；`msmsd` mask bit0=eMMC、bit1=SD 沿用 |
| 根文件系统 | microSD：MBR 单分区 type `0xAF` @ LBA 2048，`msmsd=2` 只开 SD 槽，eMMC 完全不碰且驱动里 eMMC 只读；无 `rd=` 时 `IOFindBSDRoot` 等 Content=`Apple_HFS` 的介质 | iOS 16：HFS+ 根镜像写 `userdata`（GPT 按名查找，写 fence 只许 userdata，`system` 起始处据报是 console 日志环，patch 0253 把它定义为 32769 扇区（1 头扇区 + 32768 环扇区 = 16MiB+512B），但真机装的是哪个版本**未核实**，须以真机 dump 核对，核对前禁止据此擦写 system）；当前分区表已被改过：`system` 100 MiB，`userdata` 起始 LBA 1585312、14,946,303,488 B（≈14,253.9 MiB，四舍五入 14,254）；原厂起始 LBA 3670016、11,829,935,616 B（≈11,281.9 MiB；旧文档写的 11,742 是把十进制 MB 当 MiB，已更正，仍以真机 GPT 为准） | **iOS 6 一期照 surnia 走 microSD 根（`msmsd=2`）**，不碰 eMMC、不破坏 iOS 16 的 userdata/system 日志环。userdata 根是二期：它的 type GUID 是 Android 的，`IOFindBSDRoot` 不会自动认，需要先解决 `rd=`/内核匹配，且 1 GiB/8 GiB 机 userdata 远小于 14 GiB、iOS 6 全量根约 647 MiB 虽装得下但必须按 GPT 实测容量校验。分区一律按 GPT 名字找、双 CRC 校验（工具 `gpt-info`），**禁止写死 LBA**——这台机已经改过一次分区表就是证据 |
| 写保护 | eMMC 只读（`sdhc_write` 拒绝） | iOS 16 写 fence：userdata 全区 + system 日志环，其余拒绝；这颗 Toshiba eMMC 写缓存关不掉、CMD23 可靠写已放弃（CHECKPOINT 2026-12-12） | iOS 6 一期保持 eMMC 只读；二期若开 userdata 写，沿用同一 fence，且不要重试 CACHE_CTRL/FLUSH_CACHE/CMD23 |

## QCDT / board-id 明细（wt86047 stock boot.img 实测）

先分清两张表：下表是 **DTB 身份**（每棵 DTB 的 `qcom,msm-id` /
`qcom,board-id` 成对 cell 属性），不是 QCDT 表项。QCDT v2 表项是单键
条目 `(platform_id, variant_id, subtype, soc_rev, offset, size)`，由身份
按笛卡尔积展开：#0 为 4×3=12 条、#1 为 12 条、#2 为 1×2=2 条（每
msm-id 一个 soc_rev 时共 26 条），远多于 3 条。stock QCDT 原样保留，
不要按身份表重建。

### DTB 身份

| DTB | msm-id（platform） | board-id variant | subtype | model |
|---|---|---|---|---|
| #0（`dtb_0_msm8916.dtb`） | 206, 248, 249, 250 | `0x1000B`, `0x1010B`, `0x3010B` | 12 | MSM 8916 QRD SKUI |
| #1 | 206, 248, 249, 250 | `0x1000B`, `0x1010B`, `0x3010B` | 13 | MSM 8916 QRD SKUI |
| #2 | 239（MSM8939v3） | `0x1000B`, `0x2000B` | 11 | MSM8939v3.0 QRD SKUK |

### QCDT 表项

QCDT v2 表项字段：`platform_id, variant_id, subtype, soc_rev, offset, size`，
条数由上表身份展开（见上），以 `qcdt-info` 实读为准。
LK 从 SMEM board info 读 platform/variant/subtype 再选表项；#2 是
MSM8939 的树，这台 8916 机永远选不到，但删掉它会改变 dt_size 和表项数，
一期不要动 stock QCDT 的任何字节。改 DTB（如加 spin-table 节点）走
`inject-qcdt.py` 等长替换，并保持表头不动。

## 工具用法

```sh
python3 tools/ios6_wt88047_board.py dtb <stock-dtb>          # 身份/carve-out
python3 tools/ios6_wt88047_board.py qcdt-info <qcdt.bin>     # 表项与匹配键
python3 tools/ios6_wt88047_board.py qcdt-select <qcdt.bin> \
    --platform 206 --variant 0x3010b --subtype 12            # LK 候选
python3 tools/ios6_wt88047_board.py ram-plan --ram-mib 1024  # 或 2048
python3 tools/ios6_wt88047_board.py gpt-info <gpt-dump> --root-size <bytes>
python3 tests/test_ios6_wt88047_board.py                     # 合成数据测试
WT88047_DTB=board/dtb_0_msm8916.dtb python3 tests/test_ios6_wt88047_board.py
```

## 真机侦察清单（刷机前，只读）

型号与版本：

- [ ] 机身/包装型号：具体型号代码（实测机为 2014813）；`fastboot getvar product`、`getvar variant` 原文
- [ ] 内存版本：1 GiB 还是 2 GiB（设置-关于本机，或 TWRP 里 `/proc/meminfo` 的 MemTotal 原文）
- [ ] eMMC 容量：8 GiB 还是 16 GiB（TWRP `cat /sys/block/mmcblk0/size`，扇区数原文）

board-id 与 LK 行为：

- [ ] LK 实际选中的 DTB：shim 首启屏显的 model + msm-id/board-id 全对（不是只打第一对）；或 Android 下 `/proc/device-tree/qcom,board-id`、`qcom,msm-id` 原始字节
- [ ] 完整 board 键（platform/variant/subtype/soc_rev）与 LK 实际选中的树（subtype 12/13 区分 #0/#1，11 只出现在 platform 239 的 #2 上，单看 subtype 不够）
- [ ] r2 DTB 指针实际地址（验证 tags 是否被强制到 `0x81E00000`）
- [ ] `/chosen` 里 LK 填的 `linux,initrd-start/end` 与 bootargs 全文（验证 ramdisk 是否强制 `0x82000000`）
- [ ] LK 填好的 `/memory` reg 全文：几条 bank、各自 base/size（2 GiB 机尤其要看 `0xC0000000` 以上怎么报）
- [ ] fastboot download scratch 地址/大小（决定 rootfs 容器能否照 surnia 放 `0x90000000`、GPU 池能否用 `0x90000000-0xA0000000`）；先用小镜像 `fastboot boot` 探，不要先刷
- [ ] 当前 boot 分区里是 aboot 直启还是 lk2nd（`fastboot getvar product` 是 `WT86047` 还是 `lk2nd-msm8916`）；iOS 6 shim 是 AArch32 入口，lk2nd 的 spin-table 约定与 surnia 的 TZ 多核启动不是一回事，SMP 子任务需单独确认

分区（只读 dump 喂 `gpt-info`；所需扇区数 = entry_lba + ceil(条目数×条目大小/512)，128×128 几何时才是 34）：

- [ ] GPT 全表：每分区 name / first_lba / sectors / type GUID（TWRP `fdisk -l /dev/block/mmcblk0` 或 by-name 链接 + `start`/`size` sysfs）
- [ ] `userdata`、`system`、`boot`、`recovery`、`persist`、`modem` 的确切大小；确认 system 是否已被缩到 100 MiB、日志环是否还在
- [ ] microSD 卡容量与现状（iOS 6 一期根在卡上，整卡会被 MBR+0xAF 覆盖，先确认卡上无数据）

以上任何一项与本文表格不符，以真机为准并回改工具里的 profile 常量；
尤其 RAM bank 划分、subtype、userdata 容量三项不许猜。

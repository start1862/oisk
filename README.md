# oisk

**oisk 是 Linux 的一个移植分支** —— 把 Linux 内核移植到 SUBLEQ 单指令集机器上，作为一个独立的体系结构分支来维护。

名字里 `ois` 指单指令集（One Instruction Set），`k` 指 kernel。

## 定位：这是一条 Linux 分支，不是指令集实验

这里的核心工作不是「用单指令集写点程序」，而是**让 Linux 跑起来**：

- 沿用 Linux 的内核分层与命名：`start_kernel` / `setup_arch` / `mm` / `lib`
- 移植 Linux 头文件与基础库（见 `kernel_port/`），保持与上游一致的 GPL-2.0-only
- 提供该分支的体系结构目录 `kernel/arch/oisc/`，角色等同于其他移植里的 `arch/arm`、`arch/riscv`
- SUBLEQ 只是这个分支的目标 ISA，和 ARM、MIPS、RISC-V 处于同一层位置

也就是说：**上游是 Linux，本仓库是它的一条新架构分支。**

## 分支结构

```
kernel/arch/oisc/          体系结构相关代码（对应上游 arch/<arch>）
  kernel/setup.c           setup_arch：上报内存、拉起早期串口
  kernel/start_kernel.c    启动路径与横幅输出
  mm/alloc.c               free-list 物理页分配器
  lib/memcpy.c, delay.c    基础库
  include/asm/             体系结构头文件

kernel_port/               从 Linux 内核移植/改编的部分
  include/linux/*.h        kernel.h / init.h / types.h / export.h / string.h / timex.h
  include/asm/*.h          delay.h / param.h / processor.h
  lib/delay.c              延迟实现
  tests/                   移植部分的自测

oscc.py                    C 子集编译器，产出该 ISA 的目标代码
osma.py                    汇编器与符号表
preproc.py                 C 预处理器
sim.py                     模拟器（MMIO UART / 时钟 / 中断）
oishw.py                   硬件视图定义

ko/                        启动链组装
  build_ko.py              产出 core BIOS + kernel.bin + elfloader.ko + init.elf
  build_iso.py             打包为可启动 ISO 9660 镜像

tests/                     回归测试套件（tests/run_all.sh 一键全跑）
```

> 注：体系结构目录沿用了历史命名 `oisc`，与项目名 `oisk` 并存；两者指的是同一条分支。

## 快速开始

```sh
# 编译内核镜像
python3 oscc.py -Ikernel/arch/oisc/include kernel/t_boot.c /tmp/kernel.bin

# 在模拟器上启动
python3 sim.py /tmp/kernel.bin

# 回归测试
./tests/run_all.sh

# 启动链：BIOS -> 内核主体 -> 内核模块 -> 用户态
python3 ko/build_ko.py            # 产出 core/kernel.bin/elfloader.ko/init + oisk_hd.bin
python3 tests/ko_e2e_test.py      # 11/11 链路校验

# 打包成可启动 ISO
python3 ko/build_iso.py           # 产出 oisk.iso（System Area 内嵌启动盘）
python3 tests/iso_e2e_test.py     # ISO 结构 + 内容 + 整链启动校验
```

## 当前状态

| 里程碑 | 状态 |
|---|---|
| 体系结构骨架（setup_arch / start_kernel / 早期串口） | 已完成 |
| Linux 头文件与基础库移植（`kernel_port/`） | 已完成 |
| free-list 物理页分配器 | 已完成 |
| 多级启动链（BIOS → kernel → ko 模块 → 用户态 ELF） | 已完成 |
| ISO 9660 可启动镜像 | 已完成 |
| 中断 / 调度 / 驱动 | 后续里程碑 |

## 关于目标 ISA

SUBLEQ 是本分支的目标指令集：`mem[b] -= mem[a]; if (mem[b] <= 0) goto c`。
它是唯一原生指令，其余一切（比较、跳转、调用约定）都由它组合而来。
这是该架构的实现细节，而非本项目的定位——本项目的定位是**为 Linux 增加一条这样的分支**。

## License

GPL-2.0-only。

本项目包含从 Linux 内核移植/改编的头文件与代码
（`kernel_port/include/linux/*`、`kernel_port/include/asm/*`、`kernel_port/lib/delay.c` 等），
这些文件保持 Linux 内核的 GPL-2.0-only 许可。其余自研代码（工具链 oscc/osma/sim、
内核 arch 等）同样以 GPL-2.0-only 授权，与 Linux 内核许可证保持一致。
参见 [LICENSE](LICENSE)。

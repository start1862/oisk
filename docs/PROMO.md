# oisk

**A Linux architecture port branch that boots on a one-instruction machine.**

SUBLEQ has exactly one instruction:

```text
mem[b] -= mem[a]
if (mem[b] <= 0) goto c
```

No add. No move. No compare. No call. No return. Everything above is built out
of that single line — including a kernel with modules, an ELF loader, and a
syscall ABI.

## Demo

```
$ python3 tests/ko_e2e_test.py

--- serial output ---
oisk: core boot
loading kernel.bin from disk...
kernel loaded, jumping to kernel
oisk: kernel.bin (kernel)
kernel: loading module elfloader.ko...
kernel: module loaded, kernel+module merged, jumping to module
oisk: elfloader.ko (module) loaded & merged
init.elf: magic ok
init.elf: PT_LOAD segments loaded, jumping to e_entry
hello from user space via kernel puts!
ko ABI: jump_dyn trampoline works.
--- steps=4694 halted=True ---
KO CHAIN OK: 11/11 tokens in order
```

Four independent files on disk, merged in memory at boot, ending in a userspace
program making syscalls. 4694 instructions total. The whole boot disk is 32 KB.

## What actually happens at boot

Nothing here is a stub or a banner-only fake. Each stage loads the next from
disk via MMIO, so every stage has to genuinely work or the chain dies.

```text
LBA 0..11    kernel.bin      12 sectors
LBA 12..27   elfloader.ko     4 KB, a kernel module
LBA 28..43   init.elf         1 KB, a word-addressed ELF
```

1. **core (BIOS)** — prints a banner, issues the disk MMIO command
   (`CMD=14, DAT=buf, DAT=(1<<24)|(12<<16)|0`), copies 12 sectors to
   `0x100000`, jumps there.
2. **kernel.bin** — real kernel code: the ko ABI (services, exit, shared
   trampoline) plus a module loader. Reads 16 sectors from LBA 12 into
   `0x101000` so kernel and module become one merged image in RAM.
3. **elfloader.ko** — a *kernel module*, not the kernel. Loads init.elf from
   LBA 28, verifies `0x464c457f`, walks the program headers, copies `PT_LOAD`
   segments word by word to `0x500000`, jumps to `e_entry`.
4. **init.elf** — userspace. Calls kernel services through the ko ABI, gets
   replies, exits.

## The interesting part: syscalls without a `call` instruction

There is no call stack instruction, no return instruction, no registers. A
userspace→kernel call works by rewriting the kernel's own code at runtime:

```text
userspace writes the target into the shared trampoline's C field
  subleq tplA, tplB, tplC     ; tplC is data that the CPU treats as code
```

The patch stub then fills `K_A0` (argument) and `K_RET` (return address, stored
**negated**), points `tplC` at the kernel service, and jumps. The service
returns by negating `K_RET` back into `tplC`. One shared cell serves every call
site in both directions. It is self-modifying code used as a calling convention.

Nested calls, module loading, and the ELF copy loop all use the same trick:
patch a cell's operand field, then execute through it.

## Self-hosted toolchain

No C compiler, no linker, no binutils. The kernel and userspace are built by
tools in this repo:

| tool | role |
|---|---|
| `oscc.py` | C-subset compiler (preprocessor, structs, arrays, pointers, macros) |
| `preproc.py` | C preprocessor |
| `osma.py` | SUBLEQ assembler, symbol table, const pool, self-modifying trampolines |
| `sim.py` | strict simulator: MMIO UART, clock, GPU/disk command channel |

`oscc.py` has no variadic functions and no statement expressions, so kernel code
is written to a restricted C subset. Global state is reached through a fixed
global block instead of a stack frame.

## Linux lineage

The layout follows upstream Linux deliberately, not decoratively:

- `kernel/arch/oisc/` plays the role of `arch/<arch>` — same layer position as
  `arch/arm` or `arch/riscv`
- `setup_arch` reports DRAM and brings up the early console
- `start_kernel` runs the boot path and park loop
- `kernel_port/` holds headers and library code adapted from Linux
  (`kernel.h`, `init.h`, `types.h`, `processor.h`, `delay.c`), kept under
  GPL-2.0-only to match upstream

SUBLEQ is the *target ISA* of this branch. The branch is the point.

## Status

| milestone | state |
|---|---|
| arch skeleton (`setup_arch`, `start_kernel`, early UART) | done |
| Linux header/lib port (`kernel_port/`) | done |
| free-list physical page allocator | done |
| multi-stage boot (BIOS → kernel → module → userspace ELF) | done |
| bootable ISO 9660 image (El Torito) | done |
| interrupts / scheduling / drivers | next |

Honest scope: this boots a four-stage chain and runs userspace that performs
syscalls. It does not yet schedule, handle interrupts, or drive real hardware.
`arch/oisc` keeps its historical name while the project is `oisk` — same branch.

## Build and run

```sh
python3 oscc.py -Ikernel/arch/oisc/include kernel/t_boot.c /tmp/kernel.bin
python3 sim.py /tmp/kernel.bin

./tests/run_all.sh                 # full regression suite

python3 ko/build_ko.py             # core + kernel.bin + elfloader.ko + init.elf
python3 tests/ko_e2e_test.py       # 11/11 boot chain tokens

python3 ko/build_iso.py            # bootable ISO 9660
python3 tests/iso_e2e_test.py      # ISO structure + full boot
```

Python 3 only. No external dependencies.

## Compared to other SUBLEQ projects

Most SUBLEQ work targets Forth (eForth on a 16-bit machine, self-hosting
interpreters) or provides a CPU/interpreter alone. The notable OS-grade effort
is Dawn OS, which is written in its own high-level Dawn language and
cross-compiled.

oisk differs in the boring way: **the OS is written in a C subset and compiled
by a toolchain in the repo, and there is a Linux-shaped arch port with modules
and an ELF loader.** If you want to see how far you can push familiar kernel
structure onto one instruction, that is the experiment here.

## License

GPL-2.0-only. Files adapted from the Linux kernel (`kernel_port/`) stay under
GPL-2.0-only; the rest is licensed the same way to match.

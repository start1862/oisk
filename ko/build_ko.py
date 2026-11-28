#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""oisk ko mechanism - core BIOS + kernel.bin (kernel) + ko modules + init.

The ko mechanism (validated in the OISKOS work) is the heart of this OS.
The key design point: a *.ko file is a KERNEL MODULE, NOT the whole kernel.
It stays as a separate file on disk, and at boot it is loaded INTO memory
and merged with the kernel into ONE combined image.

Boot chain (independent files on disk, merged in memory):
  1. core (BIOS) prints a banner, issues QEMU DISK MMIO (GPU cmd 14) to
     copy kernel.bin off the virtual disk into RAM at KERNEL_LOAD, jumps.
  2. kernel.bin is the kernel proper: ko ABI (srv_puts/srv_exit/trampoline)
     plus a module loader that copies a ko module from disk to MOD_LOAD
     (right after the kernel) and jumps into it - kernel + module become
     ONE merged kernel image in memory.
  3. elfloader.ko is a KERNEL MODULE. It contains ONLY the ELF loader
     (parse init.elf, copy PT_LOAD segments, jump to e_entry). It calls
     kernel services through the ko ABI like any other module code.
  4. init.elf is userland. It calls kernel services through the ko ABI:
     - args    in k_A0 / k_A1  (fixed global words at 0x20000/0x20004)
     - retaddr in k_RET stored NEGATED ( -retaddr )
     - calls go through a GLOBAL SHARED jump_dyn self-modifying trampoline
       cell: its C field word ("dynC", tpl_cell+2) holds the *next target*
       (stored NEGATED as the A operand of subleq Z,Z,dynC).
       A call site is:
         clear dynC                    (subleq dynC,dynC)
         dynC = -local patch entry     (subleq -patch,dynC)
         jump trampoline               (subleq Z,Z,tpl)
       the patch code then:
         k_A0 = str ; k_RET = -retaddr
         dynC = -kernel service        (subleq -srv,dynC)
         jump trampoline               -> service runs
       the service returns by:
         dynC = 0 - k_RET = retaddr    (subleq k_RET,dynC)
         jump trampoline               -> back to the call site
  5. Two-pass linking: pass 1 assembles the kernel and records absolute
     addresses of its services/trampoline; pass 2 assembles init.elf and
     the module with those injected as externs (K_SRV_PUTS/K_TPL/K_DYN/
     K_EXIT), exactly like OISKOS resolved inter-module symbols.
Everything is assembled with the in-repo osma.py, self-hosted toolchain.
"""
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from osma import Asm, L, C, G, write_words  # noqa: E402

# ---- layout constants (word addresses) ----
KERNEL_LOAD = 0x100000      # core: where DISK copies kernel.bin
KERNEL_MAX_SECTORS = 12     # kernel.bin room on disk / in RAM (6144B)
MOD_LOAD = 0x101000         # kernel loads ko modules right after itself
MOD_MAX_SECTORS = 16        # module room (8192B)
ELF_BASE = 0x400000         # stage init.elf image here
INIT_BASE = 0x500000        # init.elf PT_LOAD p_paddr / entry
INIT_SECTORS = 16           # init.elf may use up to 16 sectors (8192B)

# ko ABI fixed global words
K_A0 = 0x20000
K_A1 = 0x20004
K_RET = 0x20008

# ELF constants (WORD-addressed on OISC: DISK converts every 4 ELF bytes
# into one 32-bit memory word)
#   word  0        = e_ident[0..3]  = magic 0x464c457f
#   word  4..5     = e_type/e_machine/e_version (ignored)
#   word  6        = e_entry            (word address)
#   word  7        = e_phoff            (WORD offset of phdr table)
#   word 11 low16  = e_phnum
#   phdr (8 words): +0 p_type, +1 p_offset(w), +2 p_vaddr(w),
#                   +3 p_paddr(w), +4 p_filesz(words), rest ignored
ELF_MAGIC_VAL = 0x464c457f   # "\x7fELF" little-endian
PHDR_WORDS = 8

# ---- disk layout: independent files, loaded in order and merged ----
#   LBA 0..KERNEL_MAX_SECTORS-1            : kernel.bin
#   LBA KERNEL_MAX_SECTORS..               : elfloader.ko module
#   LBA KERNEL_MAX_SECTORS+MOD_MAX_SECTORS.. : init.elf
KERNEL_LBAS = KERNEL_MAX_SECTORS
MOD_LBA = KERNEL_LBAS
INIT_LBA = KERNEL_LBAS + MOD_MAX_SECTORS


def load_word(a, slot, addr):
    """slot = -mem[addr]  (negated word load from a CONSTANT word addr)."""
    a.sq(a.slot(slot), a.slot(slot))                    # slot = 0
    a.sq(a.fixed('LW_%d' % addr, addr), a.slot(slot))   # slot = -mem[addr]


def load_rel(a, slot, word_off):
    """slot = -mem[+phcur + word_off] using current 'phcur' slot value
    (phcur holds NEGATED word address).  Patch the loader cell's A field
    with the positive address (0 - phcur [+ word_off]) and read through it."""
    a.sq(a.slot(slot), a.slot(slot))                    # slot = 0
    a.sq(a.field_addr(L('ldr_%s' % slot), 0),
         a.field_addr(L('ldr_%s' % slot), 0))           # A = 0
    a.sq(a.slot('phcur'), a.field_addr(L('ldr_%s' % slot), 0))  # A = +phcur
    for _ in range(word_off):
        a.sq(a.const(-1), a.field_addr(L('ldr_%s' % slot), 0))
    a.label('ldr_%s' % slot)
    a.sq(a.field_addr(L('ldr_%s' % slot), 0), a.slot(slot),
         a.field_addr(L('ldr_after_%s' % slot)))        # slot = -mem[A]
    a.label('ldr_after_%s' % slot)


def set_ptr(a, cell_name, slot_neg):
    """Patch `cell_name`'s A field := +ptr, where `slot_neg` holds -ptr."""
    a.sq(a.field_addr(L(cell_name), 0), a.field_addr(L(cell_name), 0))  # A=0
    a.sq(a.slot(slot_neg), a.field_addr(L(cell_name), 0))               # A=+ptr


def set_ptrb(a, cell_name, slot_neg):
    """Patch `cell_name`'s B field := +ptr, where `slot_neg` holds -ptr."""
    a.sq(a.field_addr(L(cell_name), 1), a.field_addr(L(cell_name), 1))  # B=0
    a.sq(a.slot(slot_neg), a.field_addr(L(cell_name), 1))               # B=+ptr


_bz_counter = [0]


def branch_zero(a, vslot, target):
    """Emit: if mem[vslot] == 0 goto target, else fall through.
    Two-sided test (v<=0 then v>=0) since subleq only gives <= 0.
    Clobbers only a scratch slot 'w'."""
    _bz_counter[0] += 1
    i = _bz_counter[0]
    le = 'bz_le_%d' % i
    nz = 'bz_nz_%d' % i
    a.sq(a.const(0), a.slot(vslot), a.field_addr(L(le)))
    a.sq(a.const(0), a.const(0), a.field_addr(L(nz)))
    a.label(le)                                   # here v <= 0
    a.sq(a.slot('w'), a.slot('w'))                # w = 0
    a.sq(a.slot(vslot), a.slot('w'))              # w = -v
    a.sq(a.const(0), a.slot('w'), a.field_addr(L(target)))  # v >= 0 -> target
    a.label(nz)


def emit_disk_read(a, lba, nsec, bufword):
    """Emit mmio sequence: DISK(bufword, (1<<24)|(nsec<<16)|lba)."""
    a.mmio_w('CMD', 14)
    a.mmio_w('DAT', bufword)
    a.mmio_w('DAT', (1 << 24) | (nsec << 16) | lba)


# ---- core (BIOS) ----
def build_core():
    a = Asm()
    a.label('start')
    a.puts('oisk: core boot')
    a.puts('loading kernel.bin from disk...')
    op = (1 << 24) | (KERNEL_LBAS << 16) | 0
    a.mmio_w('CMD', 14)
    a.mmio_w('DAT', KERNEL_LOAD)
    a.mmio_w('DAT', op)
    a.puts('kernel loaded, jumping to kernel')
    a.jmp(a.fixed('KERNEL_ENTRY', KERNEL_LOAD))
    return a


# ---- kernel: kernel.bin ----
# The kernel proper: ko ABI (puts/exit/trampoline) + a module loader that
# copies a module from disk into MOD_LOAD (right after the kernel) so
# kernel + module become ONE merged image in memory.  The actual ELF
# loading lives in the module.
def build_kernel():
    a = Asm(base=KERNEL_LOAD)
    a.label('entry')
    a.fixed('K_A0', K_A0)
    a.fixed('K_RET', K_RET)

    a.puts('oisk: kernel.bin (kernel)')
    a.puts('kernel: loading module elfloader.ko...')
    # load MOD_MAX_SECTORS sectors of module file from disk LBA MOD_LBA
    # into RAM just past the kernel (MOD_LOAD).
    emit_disk_read(a, MOD_LBA, MOD_MAX_SECTORS, MOD_LOAD)
    a.puts('kernel: module loaded, kernel+module merged, jumping to module')
    # module entry is at MOD_LOAD word 0 (mod_entry).
    a.jmp(a.fixed('MOD_ENTRY', MOD_LOAD))

    # ---- srv_puts: print NUL-terminated string at k_A0 ----
    # (placed AFTER the module-entry jump so module entry stays at MOD+0)
    a.label('srv_puts')
    a.sq(a.slot('np'), a.slot('np'))          # np = 0
    a.sq(a.fixed('K_A0', K_A0), a.slot('np')) # np = -P
    a.label('loop')
    a.sq(a.slot('ch'), a.slot('ch'))
    # patch lda_cell A := +ptr (= 0 - np)
    a.sq(a.field_addr(L('lda_cell'), 0), a.field_addr(L('lda_cell'), 0))
    a.sq(a.slot('np'), a.field_addr(L('lda_cell'), 0))
    a.label('lda_cell')
    a.sq(a.field_addr(L('lda_cell'), 0), a.slot('ch'),
         a.field_addr(L('after_ld')))         # ch = -mem[ptr]; goto after_ld
    a.label('after_ld')
    a.sq(a.slot('c'), a.slot('c'))            # c = 0
    a.sq(a.slot('ch'), a.slot('c'))           # c = char (0 - (-char))
    a.sq(a.const(0), a.slot('c'), a.field_addr(L('done')))  # c==0->done
    a.sq(a.slot('m'), a.slot('m'))            # m = 0
    a.sq(a.slot('c'), a.slot('m'))            # m = -char
    a.sq(a.slot('m'), a.reg('TX'))            # TX = char
    a.sq(a.const(1), a.slot('np'))            # np -= 1 (ptr += 1)
    a.sq(a.const(0), a.const(0), a.field_addr(L('loop')))
    a.label('done')
    # return via shared jump_dyn trampoline C field (tpl_cell+2)
    a.sq(a.field_addr(L('tpl_cell'), 2), a.field_addr(L('tpl_cell'), 2))
    a.sq(a.fixed('K_RET', K_RET), a.field_addr(L('tpl_cell'), 2))
    a.sq(a.const(0), a.const(0), a.field_addr(L('tpl_cell'), 0))

    # ---- shared jump_dyn trampoline cell ----
    # subleq Z,Z,dynC : C field (tpl_cell+2) is DYNAMICALLY patched to
    # the next target; the CPU jumps to whatever it holds.
    a.label('tpl_cell')
    a.sq(a.const(0), a.const(0), a.const(0))

    # ---- srv_ldmod: kernel module-loader ABI entry ----
    # The kernel has already copied the module image from disk into
    # MOD_LOAD; this entry acknowledges the merge.
    a.label('srv_ldmod')
    a.puts('kernel: module merged - kernel + module = one image')

    # ---- srv_exit: halt ----
    a.label('srv_exit')
    a.sq(a.const(0), a.const(0), a.const(0))
    return a


# ---- kernel module: elfloader.ko ----
# Separate file on disk; at runtime the kernel loads it into MOD_LOAD
# (right after the kernel) so the two become ONE merged kernel image.
def build_elfloader(extern_map):
    a = Asm(base=MOD_LOAD)
    a.label('mod_entry')
    a.puts('oisk: elfloader.ko (module) loaded & merged')
    # ---- ELF loader ----
    # load init.elf from disk LBA INIT_LBA into ELF_BASE
    emit_disk_read(a, INIT_LBA, INIT_SECTORS, ELF_BASE)

    # --- magic check: d = magic - M ; d==0 -> ok ---------------------
    a.sq(a.slot('mg'), a.slot('mg'))                    # mg = 0
    a.sq(a.fixed('ELF_M0', ELF_BASE), a.slot('mg'))     # mg -= magic
    a.sq(a.const(-ELF_MAGIC_VAL), a.slot('mg'))         # mg += M
    branch_zero(a, 'mg', 'magic_ok')
    a.sq(a.const(0), a.const(0), a.field_addr(L('elf_bad')))

    a.label('magic_ok')
    a.puts('init.elf: magic ok')

    # --- e_entry / e_phoff / e_phnum --------------------------------
    load_word(a, 'epn', ELF_BASE + 6)      # epn    = -e_entry
    load_word(a, 'phoffn', ELF_BASE + 7)   # phoffn = -e_phoff
    load_word(a, 'phnumn', ELF_BASE + 11)  # phnumn = -e_phnum

    # basen = -ELF_BASE (subtract +ELF_BASE from 0)
    a.sq(a.slot('basen'), a.slot('basen'))
    a.sq(a.const(ELF_BASE), a.slot('basen'))

    # phcur = -(ELF_BASE + e_phoff) = -ELF_BASE - phoff
    a.sq(a.slot('phcur'), a.slot('phcur'))
    a.sq(a.const(ELF_BASE), a.slot('phcur'))
    a.sq(a.slot('t'), a.slot('t'))
    a.sq(a.slot('phoffn'), a.slot('t'))                 # t = +phoff
    a.sq(a.slot('t'), a.slot('phcur'))                  # phcur -= phoff

    a.sq(a.slot('idx'), a.slot('idx'))     # idx = 0

    a.label('ph_loop')
    # --- if idx >= phnum -> ph_done ---------------------------------
    a.sq(a.slot('pn'), a.slot('pn'))
    a.sq(a.slot('phnumn'), a.slot('pn'))                # pn = phnum
    a.sq(a.slot('t'), a.slot('t'))
    a.sq(a.slot('idxn'), a.slot('idxn'))
    a.sq(a.slot('idx'), a.slot('idxn'))                 # idxn = -idx
    a.sq(a.slot('idxn'), a.slot('t'))                   # t = idx
    a.sq(a.slot('pn'), a.slot('t'))                     # t = idx - phnum
    # t <= 0 -> t_le0 ; else (t > 0) -> done
    a.sq(a.const(0), a.slot('t'), a.field_addr(L('ph_t_le0')))
    a.sq(a.const(0), a.const(0), a.field_addr(L('ph_done')))
    a.label('ph_t_le0')
    branch_zero(a, 't', 'ph_done')   # t==0 -> done (idx==phnum)

    # --- p_type = *phcur ; want p_type == 1 (PT_LOAD) ---------------
    a.sq(a.slot('tn'), a.slot('tn'))
    set_ptr(a, 'rd_t', 'phcur')
    a.label('rd_t')
    a.sq(a.field_addr(L('rd_t'), 0), a.slot('tn'), a.field_addr(L('rd_t2')))
    a.label('rd_t2')                                       # tn = -p_type
    a.sq(a.slot('t'), a.slot('t'))
    a.sq(a.slot('tn'), a.slot('t'))                        # t = p_type
    a.sq(a.const(1), a.slot('t'))                          # t = p_type-1
    branch_zero(a, 't', 'ph_type_ok')
    a.sq(a.const(0), a.const(0), a.field_addr(L('ph_next')))
    a.label('ph_type_ok')

    load_rel(a, 'pon', 1)
    load_rel(a, 'ppn', 3)
    load_rel(a, 'pfn', 4)

    # src = -(ELF_BASE + p_offset)
    a.sq(a.slot('t'), a.slot('t'))
    a.sq(a.slot('pon'), a.slot('t'))            # t = +p_offset
    a.sq(a.slot('src'), a.slot('src'))
    a.sq(a.const(ELF_BASE), a.slot('src'))      # src = -ELF_BASE
    a.sq(a.slot('t'), a.slot('src'))            # src = -ELF_BASE - p_offset
    # dst = -p_paddr
    a.sq(a.slot('t'), a.slot('t'))
    a.sq(a.slot('ppn'), a.slot('t'))            # t = +p_paddr
    a.sq(a.slot('dst'), a.slot('dst'))
    a.sq(a.slot('t'), a.slot('dst'))            # dst = -p_paddr
    # cn = -p_filesz (negative word count; increments by 1 toward 0)
    a.sq(a.slot('t'), a.slot('t'))
    a.sq(a.slot('pfn'), a.slot('t'))            # t = +p_filesz
    a.sq(a.slot('cn'), a.slot('cn'))
    a.sq(a.slot('t'), a.slot('cn'))             # cn = -p_filesz
    a.label('copy_loop')
    # cn == 0 -> done ; cn < 0 -> copy one more word.
    branch_zero(a, 'cn', 'copy_done')
    a.sq(a.slot('wn'), a.slot('wn'))
    set_ptr(a, 'ld_w', 'src')
    a.label('ld_w')
    a.sq(a.field_addr(L('ld_w'), 0), a.slot('wn'), a.field_addr(L('ld_w2')))
    a.label('ld_w2')                                       # wn = -word
    set_ptrb(a, 'st_w', 'dst')
    a.label('st_w')
    a.sq(a.slot('wn'), a.field_addr(L('st_w'), 1),
         a.field_addr(L('st_w2')))
    a.label('st_w2')
    a.sq(a.const(1), a.slot('src'))
    a.sq(a.const(1), a.slot('dst'))
    a.sq(a.const(-1), a.slot('cn'))      # cn += 1
    a.sq(a.const(0), a.const(0), a.field_addr(L('copy_loop')))
    a.label('copy_done')

    a.label('ph_next')
    a.sq(a.const(PHDR_WORDS), a.slot('phcur'))
    a.sq(a.const(-1), a.slot('idx'))     # idx += 1
    a.sq(a.const(0), a.const(0), a.field_addr(L('ph_loop')))

    a.label('ph_done')
    a.puts('init.elf: PT_LOAD segments loaded, jumping to e_entry')
    # dynamic jump to e_entry via trampoline C field
    a.sq(a.field_addr(L('jmp_tpl'), 2), a.field_addr(L('jmp_tpl'), 2))
    a.sq(a.slot('epn'), a.field_addr(L('jmp_tpl'), 2))
    a.label('jmp_tpl')
    a.sq(a.const(0), a.const(0), a.const(0))

    a.label('elf_bad')
    a.puts('init.elf: BAD ELF MAGIC - halt')
    a.sq(a.const(0), a.const(0), a.const(0))
    return a


def emit_kcall(a, str_label, ret_label):
    """Emit a jump_dyn call site: print global string str_label, continue
    at ret_label.  Uses the SHARED trampoline cell in the kernel whose C
    field (tpl_cell+2) is dynamically patched to the next target."""
    # (1) tplC = 0                      subleq tplC, tplC
    a.sq(a.fixed('K_DYN', 0), a.fixed('K_DYN', 0))
    # (2) tplC = -patch_entry           subleq -patch, tplC
    a.sq(a.addr_of(L('kpatch_%s' % str_label), negate=True),
         a.fixed('K_DYN', 0))
    # (3) jump trampoline               subleq Z,Z,tpl
    a.sq(a.const(0), a.const(0), a.fixed('K_TPL', 0))
    a.label('kpatch_%s' % str_label)
    # patch: k_A0 = +str
    a.sq(a.fixed('K_A0', K_A0), a.fixed('K_A0', K_A0))
    a.sq(a.addr_of(G(str_label), negate=True), a.fixed('K_A0', K_A0))
    # patch: k_RET = -retaddr
    a.sq(a.fixed('K_RET', K_RET), a.fixed('K_RET', K_RET))
    a.sq(a.addr_of(L(ret_label)), a.fixed('K_RET', K_RET))
    # patch: tplC = -srv_puts
    a.sq(a.fixed('K_DYN', 0), a.fixed('K_DYN', 0))
    a.sq(a.addr_of(C('K_SRV_PUTS'), negate=True), a.fixed('K_DYN', 0))
    # jump trampoline -> tplC(srv_puts)
    a.sq(a.const(0), a.const(0), a.fixed('K_TPL', 0))
    a.label(ret_label)


# ---- userland: init.elf ----
def build_init(extern_map):
    a = Asm(base=INIT_BASE)
    a.label('start')
    a.glob('msg1', 64)
    a.glob('msg2', 64)
    emit_kcall(a, 'msg1', 'ret1')
    emit_kcall(a, 'msg2', 'ret2')
    a.sq(a.const(0), a.const(0), a.fixed('K_EXIT', 0))
    words = a.build(extern_map)
    glob_addr = {n: a.globs[n][1] for n in ('msg1', 'msg2')}
    str1 = 'hello from user space via kernel puts!\n'
    str2 = 'ko ABI: jump_dyn trampoline works.\n'
    for nm, s in (('msg1', str1), ('msg2', str2)):
        base = glob_addr[nm] - INIT_BASE
        assert base + len(s) < len(words), 'string too large for %s' % nm
        for i, ch in enumerate(s):
            words[base + i] = ord(ch) & 0xffffffff
    return a, words


def build_elf(entry, data):
    """Build a word-ELF (OISC convention).

    OISC memory is word addressed and the DISK command copies every 4 ELF
    bytes into one 32-bit word: word[i] == file bytes[4i..4i+3].  Fields
    are written in WORD units:
      word  0 = magic 0x464c457f
      word  6 = e_entry    (word address)
      word  7 = e_phoff    (word offset of phdr table)
      word 11 = e_phnum
      phdr(8 words): p_type, p_offset, p_vaddr, p_paddr, p_filesz, ...
    """
    nw = len(data) // 4            # payload word count
    e_phoff = 13                   # phdr table starts at word 13
    p_offset = e_phoff + 8         # payload starts at word 21

    hdr = struct.pack('<16sHHI', b'\x7fELF\x01\x01\x01\0', 2, 0x5a5a, 1)
    hdr += struct.pack('<II', entry, e_phoff)
    hdr += struct.pack('<II', 0, 0)
    hdr += struct.pack('<HH', 52, 32)
    hdr += struct.pack('<HH', 1, 0)
    hdr += struct.pack('<HH', 0, 0)
    assert len(hdr) == 52

    phdr = struct.pack('<IIIIIIII', 1, p_offset, entry, entry,
                       nw, nw, 7, 4)               # PT_LOAD seg
    elf = hdr + phdr + data
    while len(elf) % 512:
        elf += b'\0'
    return elf


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    out = os.path.join(here, 'out')
    os.makedirs(out, exist_ok=True)

    # ---- pass 1: core (BIOS) ----
    core = build_core()
    cw = core.build()
    core_path = os.path.join(out, 'oisk_core.bin')
    write_words(core_path, cw)
    print('core: %d words (%d B)' % (len(cw), len(cw) * 4))

    # ---- pass 2: kernel.bin (kernel proper) ----
    kern = build_kernel()
    kw = kern.build()
    kern_bin = b''.join(struct.pack('<I', w) for w in kw)
    print('kernel: %d words (%d B), labels=%s'
          % (len(kw), len(kern_bin), sorted(kern.labels)))
    if len(kern_bin) > KERNEL_LBAS * 512:
        raise ValueError('kernel.bin too large: %d B > %d B'
                         % (len(kern_bin), KERNEL_LBAS * 512))
    tpl_addr = KERNEL_LOAD + kern.labels['tpl_cell']
    export_map = {
        'K_SRV_PUTS': KERNEL_LOAD + kern.labels['srv_puts'],
        'K_TPL': tpl_addr,
        'K_DYN': tpl_addr + 2,
        'K_EXIT': KERNEL_LOAD + kern.labels['srv_exit'],
    }
    print('  kernel exports:', {k: hex(v) for k, v in export_map.items()})
    kern_path = os.path.join(out, 'kernel.bin')
    write_words(kern_path, kw)

    # ---- pass 3: elfloader.ko (kernel module) ----
    mod = build_elfloader(export_map)
    mw = mod.build()
    mod_bin = b''.join(struct.pack('<I', w) for w in mw)
    print('module(elfloader.ko): %d words (%d B), labels=%s'
          % (len(mw), len(mod_bin), sorted(mod.labels)))
    if len(mod_bin) > MOD_MAX_SECTORS * 512:
        raise ValueError('elfloader.ko too large: %d B > %d B'
                         % (len(mod_bin), MOD_MAX_SECTORS * 512))
    mod_path = os.path.join(out, 'elfloader.ko')
    open(mod_path, 'wb').write(mod_bin)

    # ---- pass 4: init.elf (userland) ----
    init, iw = build_init(export_map)
    payload = b''.join(struct.pack('<I', w) for w in iw)
    elf = build_elf(INIT_BASE, payload)
    init_path = os.path.join(out, 'init.elf')
    open(init_path, 'wb').write(elf)
    print('init: %d words, elf %d B' % (len(iw), len(elf)))
    if len(elf) > INIT_SECTORS * 512:
        raise ValueError('init.elf too large: %d B > %d B'
                         % (len(elf), INIT_SECTORS * 512))

    # ---- disk image: kernel@LBA0.., module@MOD_LBA.., init@INIT_LBA ----
    hd = bytearray(64 * 512)
    hd[0:len(kern_bin)] = kern_bin
    moff = MOD_LBA * 512
    hd[moff:moff + len(mod_bin)] = mod_bin
    ioff = INIT_LBA * 512
    hd[ioff:ioff + len(elf)] = elf
    hd_path = os.path.join(out, 'oisk_hd.bin')
    open(hd_path, 'wb').write(hd)
    print('disk: %s (%d B), kernel@LBA0(%d), module@LBA%d, init@LBA%d'
          % (hd_path, len(hd), KERNEL_LBAS, MOD_LBA, INIT_LBA))
    return 0


if __name__ == '__main__':
    sys.exit(main())

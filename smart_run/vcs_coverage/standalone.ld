ENTRY(_start)

MEMORY
{
    INST (rx) : ORIGIN = 0x00000, LENGTH = 0x40000
    DATA (rw) : ORIGIN = 0x40000, LENGTH = 0x40000
}

SECTIONS
{
    .text ORIGIN(INST) : { *(.text.startup*) *(.text*) } > INST
    .rodata : { *(.rodata*) *(.srodata*) *(.eh_frame*) } > INST
    .data ORIGIN(DATA) : { *(.data*) *(.sdata*) } > DATA
    .bss (NOLOAD) : { *(.bss*) *(.sbss*) *(COMMON) } > DATA
}

ASSERT(DEFINED(_start) && _start == ORIGIN(INST), "_start must be defined at the Smart reset address (0x0)")

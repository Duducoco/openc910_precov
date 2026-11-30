#!/usr/bin/env bash
set -euo pipefail

scripts=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
smart_run=$(dirname -- "$scripts")
root=$(dirname -- "$smart_run")
work="$smart_run/work"
metrics=line+branch+cond+tgl+fsm
export CODE_BASE_PATH="$root/C910_RTL_FACTORY"
export TOOL_EXTENSION=${C910_VCS_TOOL_EXTENSION:-"$root/tools/xuantie-gnu/bin"}

usage() {
    printf 'Usage: bash %s {build BUILD_DIR|run BUILD_DIR CASE [--asm FILE.S] [--out-dir DIR] [--keep-vdb]}\n' "$0" >&2
    exit 2
}

build_asm() (
    toolchain=$(realpath -m -- "$TOOL_EXTENSION") || exit 1
    cd -- "$pending" || exit 1
    cp -- "$asm" program.S || exit 1
    "$toolchain/riscv64-unknown-elf-gcc" -mtune=c910 -march=rv64imafdcxtheadc -mabi=lp64d \
        -nostdlib -Wl,--no-relax -T "$scripts/standalone.ld" -o program.elf program.S || exit 1
    "$toolchain/riscv64-unknown-elf-objcopy" -O srec -j .text -j .rodata program.elf inst.hex || exit 1
    "$toolchain/riscv64-unknown-elf-objcopy" -O srec -j .data program.elf data.hex || exit 1
    "$smart_run/tests/bin/Srec2vmem" inst.hex inst.pat || exit 1
    "$smart_run/tests/bin/Srec2vmem" data.hex data.pat || exit 1
    rm -- inst.hex data.hex
)

[[ $# -ge 2 ]] || usage
build=$(realpath -m -- "$2")
vdb="$build/coverage.vdb"
points="$build/points.xz"
mkdir -p -- "$work"
exec 9>"$work/.vcs-coverage.lock"
flock 9

case "$1" in
    build)
        [[ $# == 2 ]] || usage
        if [[ -e "$build" ]]; then
            printf 'Choose a new VCS coverage build directory. Already exists: %s\n' "$build" >&2
            exit 1
        fi
        mkdir -p -- "$build"
        if ! make -C "$smart_run" compile SIM=vcs VCS_BUILD_DIR="$build" > "$build/build.log" 2>&1; then
            printf 'VCS build failed. See %s\n' "$build/build.log" >&2
            exit 1
        fi
        python3 "$scripts/index.py" index "$vdb" "$points" --simv "$build/simv"
        touch "$build/build-ready"
        ;;
    run)
        [[ $# -ge 3 ]] || usage
        test_case=$3
        [[ "$test_case" =~ ^[A-Za-z0-9_]+$ ]] || usage
        shift 3
        asm=
        output="$build/runs/$test_case"
        keep_vdb=false
        while (( $# )); do
            case "$1" in
                --asm)
                    [[ $# -ge 2 && "$2" == *.S && -f "$2" && -r "$2" ]] || usage
                    asm=$(realpath -- "$2")
                    shift 2
                    ;;
                --out-dir)
                    [[ $# -ge 2 && -n "$2" && "$2" != --* ]] || usage
                    output=$2
                    shift 2
                    ;;
                --keep-vdb)
                    keep_vdb=true
                    shift
                    ;;
                *) usage ;;
            esac
        done
        if [[ ! -f "$build/build-ready" || ! -x "$build/simv" || ! -s "$points" ]]; then
            printf 'No completed VCS coverage build at %s\n' "$build" >&2
            exit 1
        fi
        test_data="$vdb/snps/coverage/db/testdata/$test_case"
        run_parent=$(realpath -m -- "$(dirname -- "$output")")
        run_dir="$run_parent/$(basename -- "$output")"
        if [[ -e "$run_dir" || -L "$run_dir" ]]; then
            printf 'Run output already exists: %s\n' "$run_dir" >&2
            exit 1
        fi
        if [[ -e "$test_data" ]]; then
            printf 'Native VDB test %s already exists in %s\n' "$test_case" "$vdb" >&2
            exit 1
        fi
        mkdir -p -- "$run_parent"
        pending=$(mktemp -d -- "$run_parent/$test_case.pending.XXXXXXXX")
        trap 'if [[ -d "$pending" && -d "$test_data" ]]; then rm -r -- "$test_data"; fi' EXIT
        if [[ -n "$asm" ]]; then
            build_asm > "$pending/build.log" 2>&1
        else
            make -C "$smart_run" buildcase CASE="$test_case" > "$pending/build.log" 2>&1 &&
                cp -- "$work/inst.pat" "$work/data.pat" "$pending/"
        fi || { printf 'Program build failed. See %s\n' "$pending/build.log" >&2; exit 1; }
        (
            cd -- "$pending"
            "$build/simv" -cm "$metrics" -cm_dir "$vdb" -cm_name "$test_case" > run.log 2>&1
        ) || { printf 'VCS failed. See %s\n' "$pending/run.log" >&2; exit 1; }
        if [[ ! -f "$pending/run_case.report" || $(<"$pending/run_case.report") != 'TEST PASS' ]]; then
            printf 'VCS did not report TEST PASS. See %s\n' "$pending/run.log" >&2
            exit 1
        fi
        python3 "$scripts/index.py" capture "$points" "$vdb" "$test_case" "$pending/hits.bin"
        if ! "$keep_vdb"; then
            rm -r -- "$test_data"
        fi
        mv -T --no-clobber -- "$pending" "$run_dir"
        if [[ -d "$pending" ]]; then
            printf 'Run output already exists: %s\n' "$run_dir" >&2
            exit 1
        fi
        printf '%s\n' "$run_dir/hits.bin"
        ;;
    *) usage ;;
esac

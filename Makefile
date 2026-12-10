# 覆盖 make 内建默认的 cc；环境变量或命令行传入的 CC 仍然优先
ifeq ($(origin CC),default)
CC = gcc
endif
CFLAGS ?= -O2 -Wall -Wextra -std=c11
LDLIBS ?= -lrt

all: bin/acquire bin/inspect

bin:
	mkdir -p bin

bin/acquire: elf/acquire.c elf/shared.h | bin
	$(CC) $(CFLAGS) -o $@ elf/acquire.c $(LDLIBS)

bin/inspect: elf/inspect.c elf/shared.h | bin
	$(CC) $(CFLAGS) -o $@ elf/inspect.c $(LDLIBS)

test: all
	python3 tests/test_scenarios.py

test-guard: all
	python3 tests/test_guard_recovery.py

test-all: all
	python3 tests/test_scenarios.py
	python3 tests/test_guard_recovery.py

clean:
	rm -rf bin

.PHONY: all test test-guard test-all clean

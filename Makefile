CC ?= gcc
QCC ?= qcc
CFLAGS := -O2 -Wall -Wextra -Werror -std=c11 -pthread
LDFLAGS := -lm -pthread

.PHONY: all qnx-aarch64 qnx-x86_64 test clean

all: bin/pulseguard_rtos

bin/pulseguard_rtos: src/pulseguard_rtos.c
	@mkdir -p bin
	$(CC) $(CFLAGS) $< -o $@ $(LDFLAGS)

qnx-aarch64: src/pulseguard_rtos.c
	@mkdir -p bin
	$(QCC) -Vgcc_ntoaarch64le $(CFLAGS) $< -o bin/pulseguard_rtos_qnx_aarch64 $(LDFLAGS)

qnx-x86_64: src/pulseguard_rtos.c
	@mkdir -p bin
	$(QCC) -Vgcc_ntox86_64 $(CFLAGS) $< -o bin/pulseguard_rtos_qnx_x86_64 $(LDFLAGS)

test: all
	python3 -m unittest discover -s tests -p "test_*.py" -v

clean:
	rm -rf bin

CC ?= cc
CFLAGS ?= -O2 -g -Wall -Wextra -Wno-unused-parameter -std=gnu11

OBJS = src/tdfsd.o src/link.o src/msg.o src/fs.o src/names.o src/longname.o src/prt.o src/node.o

tdfsd: $(OBJS)
	$(CC) $(CFLAGS) -o $@ $(OBJS)

src/%.o: src/%.c src/tdfsd.h src/fs.h src/names.h
	$(CC) $(CFLAGS) -c -o $@ $<

test: tdfsd
	python3 tests/test_link.py
	python3 tests/test_fs.py
	python3 tests/test_names.py
	python3 tests/test_ether.py
	python3 tests/test_route.py
	python3 tests/test_multi.py
	python3 tests/test_attach.py

clean:
	rm -f tdfsd src/*.o

.PHONY: test clean

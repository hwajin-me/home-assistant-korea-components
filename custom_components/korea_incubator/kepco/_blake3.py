"""Pure-Python BLAKE3 (32-byte digest, plain and keyed modes).

Implements the BLAKE3 specification without native dependencies so Home
Assistant installations do not need a compiled Rust wheel.
"""

from __future__ import annotations

_OUT_LEN = 32
_BLOCK_LEN = 64
_CHUNK_LEN = 1024
_FLAG_CHUNK_START = 1 << 0
_FLAG_CHUNK_END = 1 << 1
_FLAG_PARENT = 1 << 2
_FLAG_ROOT = 1 << 3
_FLAG_KEYED_HASH = 1 << 4

_IV = (
    0x6A09E667,
    0xBB67AE85,
    0x3C6EF372,
    0xA54FF53A,
    0x510E527F,
    0x9B05688C,
    0x1F83D9AB,
    0x5BE0CD19,
)

_MSG_PERMUTATION = (2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8)
_MASK32 = 0xFFFFFFFF


def _rotr(x: int, n: int) -> int:
    return ((x >> n) | (x << (32 - n))) & _MASK32


def _g(state: list[int], a: int, b: int, c: int, d: int, mx: int, my: int) -> None:
    state[a] = (state[a] + state[b] + mx) & _MASK32
    state[d] = _rotr(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & _MASK32
    state[b] = _rotr(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b] + my) & _MASK32
    state[d] = _rotr(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & _MASK32
    state[b] = _rotr(state[b] ^ state[c], 7)


def _round(state: list[int], m: list[int]) -> None:
    _g(state, 0, 4, 8, 12, m[0], m[1])
    _g(state, 1, 5, 9, 13, m[2], m[3])
    _g(state, 2, 6, 10, 14, m[4], m[5])
    _g(state, 3, 7, 11, 15, m[6], m[7])
    _g(state, 0, 5, 10, 15, m[8], m[9])
    _g(state, 1, 6, 11, 12, m[10], m[11])
    _g(state, 2, 7, 8, 13, m[12], m[13])
    _g(state, 3, 4, 9, 14, m[14], m[15])


def _compress(
    chaining_value: tuple[int, ...],
    block_words: list[int],
    counter: int,
    block_len: int,
    flags: int,
) -> tuple[int, ...]:
    state = [
        chaining_value[0],
        chaining_value[1],
        chaining_value[2],
        chaining_value[3],
        chaining_value[4],
        chaining_value[5],
        chaining_value[6],
        chaining_value[7],
        _IV[0],
        _IV[1],
        _IV[2],
        _IV[3],
        counter & _MASK32,
        (counter >> 32) & _MASK32,
        block_len,
        flags,
    ]
    m = list(block_words)
    for r in range(7):
        _round(state, m)
        if r < 6:
            m = [m[p] for p in _MSG_PERMUTATION]
    for i in range(8):
        state[i] ^= state[i + 8]
        state[i + 8] ^= chaining_value[i]
    return tuple(state)


def _words_from_bytes(block: bytes) -> list[int]:
    return [int.from_bytes(block[i : i + 4], "little") for i in range(0, 64, 4)]


class _Output:
    __slots__ = ("block_len", "block_words", "counter", "flags", "input_cv")

    def __init__(
        self,
        input_cv: tuple[int, ...],
        block_words: list[int],
        counter: int,
        block_len: int,
        flags: int,
    ) -> None:
        self.input_cv = input_cv
        self.block_words = block_words
        self.counter = counter
        self.block_len = block_len
        self.flags = flags

    def chaining_value(self) -> tuple[int, ...]:
        return _compress(
            self.input_cv, self.block_words, self.counter, self.block_len, self.flags
        )[:8]

    def root_output_bytes(self, out_len: int) -> bytes:
        out = bytearray()
        counter = 0
        while len(out) < out_len:
            words = _compress(
                self.input_cv,
                self.block_words,
                counter,
                self.block_len,
                self.flags | _FLAG_ROOT,
            )
            for w in words:
                out.extend(w.to_bytes(4, "little"))
                if len(out) >= out_len:
                    break
            counter += 1
        return bytes(out[:out_len])


class _ChunkState:
    __slots__ = (
        "block",
        "block_len",
        "blocks_compressed",
        "chaining_value",
        "chunk_counter",
        "flags",
    )

    def __init__(
        self, key_words: tuple[int, ...], chunk_counter: int, flags: int
    ) -> None:
        self.chaining_value = key_words
        self.chunk_counter = chunk_counter
        self.block = bytearray(_BLOCK_LEN)
        self.block_len = 0
        self.blocks_compressed = 0
        self.flags = flags

    def total_len(self) -> int:
        return _BLOCK_LEN * self.blocks_compressed + self.block_len

    def _start_flag(self) -> int:
        return _FLAG_CHUNK_START if self.blocks_compressed == 0 else 0

    def update(self, data: memoryview) -> None:
        idx = 0
        n = len(data)
        while idx < n:
            if self.block_len == _BLOCK_LEN:
                block_words = _words_from_bytes(bytes(self.block))
                self.chaining_value = _compress(
                    self.chaining_value,
                    block_words,
                    self.chunk_counter,
                    _BLOCK_LEN,
                    self.flags | self._start_flag(),
                )[:8]
                self.blocks_compressed += 1
                self.block = bytearray(_BLOCK_LEN)
                self.block_len = 0
            want = _BLOCK_LEN - self.block_len
            take = min(want, n - idx)
            self.block[self.block_len : self.block_len + take] = data[idx : idx + take]
            self.block_len += take
            idx += take

    def output(self) -> _Output:
        block_words = _words_from_bytes(bytes(self.block))
        return _Output(
            self.chaining_value,
            block_words,
            self.chunk_counter,
            self.block_len,
            self.flags | self._start_flag() | _FLAG_CHUNK_END,
        )


def _parent_output(
    left_cv: tuple[int, ...],
    right_cv: tuple[int, ...],
    key_words: tuple[int, ...],
    flags: int,
) -> _Output:
    return _Output(
        key_words, list(left_cv) + list(right_cv), 0, _BLOCK_LEN, flags | _FLAG_PARENT
    )


def _key_words(key: bytes) -> tuple[int, ...]:
    if len(key) != 32:
        raise ValueError("BLAKE3 key must be exactly 32 bytes")
    return tuple(int.from_bytes(key[i : i + 4], "little") for i in range(0, 32, 4))


def blake3(data: bytes, *, key: bytes | None = None, out_len: int = _OUT_LEN) -> bytes:
    """Compute BLAKE3 digest (plain or 32-byte keyed mode)."""
    if key is not None:
        kw = _key_words(key)
        flags = _FLAG_KEYED_HASH
    else:
        kw = _IV
        flags = 0

    chunk = _ChunkState(kw, 0, flags)
    cv_stack: list[tuple[int, ...]] = []
    mv = memoryview(data)
    idx = 0
    n = len(mv)

    while idx < n:
        if chunk.total_len() == _CHUNK_LEN:
            chunk_cv = chunk.output().chaining_value()
            total_chunks = chunk.chunk_counter + 1
            while total_chunks & 1 == 0:
                chunk_cv = _parent_output(
                    cv_stack.pop(), chunk_cv, kw, flags
                ).chaining_value()
                total_chunks >>= 1
            cv_stack.append(chunk_cv)
            chunk = _ChunkState(kw, chunk.chunk_counter + 1, flags)

        want = _CHUNK_LEN - chunk.total_len()
        take = min(want, n - idx)
        chunk.update(mv[idx : idx + take])
        idx += take

    output = chunk.output()
    for left_cv in reversed(cv_stack):
        output = _parent_output(left_cv, output.chaining_value(), kw, flags)
    return output.root_output_bytes(out_len)

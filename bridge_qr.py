"""Small fixed QR (version 1, byte mode, level M, mask 0) for pairing codes only."""


def _multiply(a, b):
    result = 0
    while b:
        if b & 1:
            result ^= a
        a = (a << 1) ^ (0x11d if a & 128 else 0)
        b >>= 1
    return result


def matrix(code):
    if not code.isascii() or not 1 <= len(code) <= 14:
        raise ValueError()
    bits = '0100' + format(len(code), '08b') + ''.join(format(ord(c), '08b') for c in code) + '0000'
    data = [int(bits[i:i+8], 2) for i in range(0, len(bits), 8)]
    data.extend(([236, 17]*8)[:16-len(data)])
    # One Reed-Solomon block with ten check symbols.
    parity = [0]*10
    for byte in data:
        lead = byte ^ parity.pop(0)
        parity.append(0)
        for i, coefficient in enumerate((216,194,159,111,199,94,95,113,157,193)):
            parity[i] ^= _multiply(lead, coefficient)
    stream = iter(''.join(format(n, '08b') for n in data+parity))
    cells = [[None]*21 for _ in range(21)]
    for x, y in ((3,3),(17,3),(3,17)):
        for r in range(max(y-4,0),min(y+5,21)):
            for c in range(max(x-4,0),min(x+5,21)):
                cells[r][c] = max(abs(x-c),abs(y-r)) in (0,1,3)
    for i in range(8,13):
        cells[6][i] = cells[i][6] = i%2 == 0
    for i in range(15):
        bit = bool(0x5412 & (1<<i))
        cells[i if i<6 else i+1 if i<8 else i+6][8] = bit
        cells[8][20-i if i<8 else 7 if i==8 else 14-i] = bit
    cells[13][8] = True
    for i, right in enumerate((20,18,16,14,12,10,8,5,3,1)):
        for r in (range(21) if i%2 else reversed(range(21))):
            for c in (right,right-1):
                if cells[r][c] is None:
                    cells[r][c] = (next(stream)=='1') ^ ((r+c)%2==0)
    return [''.join('1' if bit else '0' for bit in row) for row in cells]

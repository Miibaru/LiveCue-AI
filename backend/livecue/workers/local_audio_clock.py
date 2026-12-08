"""Input positions at exact 16kHz output times for one 50ms block."""
def capture_positions(rate):
    if type(rate) is not int or rate not in (16000,24000,32000,44100,48000,96000):raise ValueError('unsupported_capture_rate')
    return tuple(index*rate/16000 for index in range(800))

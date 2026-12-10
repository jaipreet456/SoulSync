from soulsync import formatting as fmt


def test_formatting():
    assert fmt.size(512) == "512 B"
    assert fmt.size(1536) == "1.5 KB"
    assert fmt.size(5 * 1024 ** 3) == "5.0 GB"
    assert fmt.duration(225.8) == "3:46"
    assert fmt.duration(3725) == "1:02:05"
    assert fmt.eta(45) == "45s" and fmt.eta(125) == "2m 05s"
    assert fmt.sample_rate(44100) == "44.1 kHz" and fmt.sample_rate(2822400) == "2.8 MHz"
    assert fmt.speed(0) == ""

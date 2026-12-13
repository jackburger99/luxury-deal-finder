import yaml

from dealfinder.config import CONFIG_DIR
from dealfinder.titlesize import clearly_wrong_size

SIZES = yaml.safe_load(open(CONFIG_DIR / "sizes.example.yaml"))


def test_clear_misses_only():
    assert clearly_wrong_size("Edward Green Chelsea oxford UK 7 E", "dress_shoes", SIZES)
    assert clearly_wrong_size("Kiton suit 46L navy", "suit", SIZES)
    assert clearly_wrong_size("Brioni trousers W38", "trousers", SIZES)
    assert not clearly_wrong_size("John Lobb City II US 10.5", "dress_shoes", SIZES)
    assert not clearly_wrong_size("Berluti oxford 9 UK 43 EU", "dress_shoes", SIZES)   # one fits
    assert not clearly_wrong_size("Lobb shoes black", "dress_shoes", SIZES)            # no size stated
    assert not clearly_wrong_size("Goyard tote", "bag", SIZES)

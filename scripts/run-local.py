"""Start desktop with a separate local-only settings profile."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from preprocessor import config as cfg

# Do this before app/main_window imports: operator QSettings remain untouched.
cfg._APP = "PreprocessorLocal"
cfg.set_store_url("http://127.0.0.1:18081")
cfg.set_admin_credential("local-only-admin")
output = ROOT / ".localdata" / "synthetic-output"
output.mkdir(parents=True, exist_ok=True)
cfg.set_output_root(str(output))

from preprocessor.app import main
if __name__ == "__main__":
    main()

"""入口：python run.py [console|bot|qq|init|reset|reload|status|memory|sim|preview|check|journal|compact]

第一次用先看 README。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from engine.app import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())

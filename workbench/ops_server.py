"""Group run monitor. Same board, ledger and evidence enforcement as the desktop base."""
from pathlib import Path
import sys
import exact_slots
import server
from board_server import BoardWorkspace


class MonitorWorkspace(BoardWorkspace):
    def state(self, pid=None):
        state=super().state(pid)
        # This is a runtime fact, never inferred from the user-facing profile label.
        state['monitor_runtime']={'executor_kind':self.sup.executor_kind,'external_model_configured':False}
        return state


if __name__=='__main__':
    server.ROOT=Path(__file__).resolve().parent/'ops'
    exact_slots.ExactWorkspace=MonitorWorkspace
    if '--exact-slots' not in sys.argv:sys.argv.append('--exact-slots')
    server.main()

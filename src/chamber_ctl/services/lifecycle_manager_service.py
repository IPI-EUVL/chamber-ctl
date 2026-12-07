
import sys

import win32serviceutil
import win32service
import win32event
import servicemanager

from ipi_ecs.services.lifecycle_manager_service import LifecycleManagerService
from chamber_ctl.backends import Backend
from chamber_ctl.subsystems.lifecycle_manager import get_subsystem_targets
from chamber_ctl.subsystems import uuids

class ChamberLifecycleManagerService(LifecycleManagerService):
    def __init__(self, args):
        super().__init__(args, uuid=uuids.UUID_LIFECYCLE_MANAGER)
        
    _svc_name_ = "chamber-ctl-LifecycleManagerService"
    _svc_display_name_ = "chamber-ctl Lifecycle Manager Service"
    _svc_description_ = "Lifecycle Manager Service for Chamber Control"
    def add_subsystems(self):
        for identifier, target in get_subsystem_targets(Backend.HARDWARE).items():
            self._lifecycle_manager.add_subsystem(identifier, target)

def main():
    if len(sys.argv) == 1:
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(ChamberLifecycleManagerService)
        servicemanager.StartServiceCtrlDispatcher()
    else:
        # Called from command line with parameters (install, start, etc.)
        win32serviceutil.HandleCommandLine(ChamberLifecycleManagerService)

if __name__ == '__main__':
    main()

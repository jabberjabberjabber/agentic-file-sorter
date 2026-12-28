package main

import (
	"os/exec"
	"syscall"
	"unsafe"
)

const createNoWindow = 0x08000000

func hideWindow(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true, CreationFlags: createNoWindow}
}

var (
	kernel32                     = syscall.NewLazyDLL("kernel32.dll")
	procCreateJobObjectW         = kernel32.NewProc("CreateJobObjectW")
	procSetInformationJobObject  = kernel32.NewProc("SetInformationJobObject")
	procAssignProcessToJobObject = kernel32.NewProc("AssignProcessToJobObject")
	killJob                      syscall.Handle
)

// One job object for every child: when Slopticopter exits, however it exits,
// Windows ends uv, Python, xberg and exiftool with it.
func init() {
	h, _, _ := procCreateJobObjectW.Call(0, 0)
	if h == 0 {
		return
	}
	// JOBOBJECT_EXTENDED_LIMIT_INFORMATION, 64-bit layout.
	var info struct {
		PerProcessUserTimeLimit int64
		PerJobUserTimeLimit     int64
		LimitFlags              uint32
		_                       uint32
		MinimumWorkingSetSize   uintptr
		MaximumWorkingSetSize   uintptr
		ActiveProcessLimit      uint32
		_                       uint32
		Affinity                uintptr
		PriorityClass           uint32
		SchedulingClass         uint32
		IoInfo                  [6]uint64
		ProcessMemoryLimit      uintptr
		JobMemoryLimit          uintptr
		PeakProcessMemoryUsed   uintptr
		PeakJobMemoryUsed       uintptr
	}
	const killOnJobClose = 0x2000
	const extendedLimitInformation = 9
	info.LimitFlags = killOnJobClose
	r, _, _ := procSetInformationJobObject.Call(h, extendedLimitInformation,
		uintptr(unsafe.Pointer(&info)), unsafe.Sizeof(info))
	if r == 0 {
		return
	}
	// The job holds this process, so every child joins it at birth; there is
	// no window in which uv could start Python outside it.
	self, _ := syscall.GetCurrentProcess()
	procAssignProcessToJobObject.Call(h, uintptr(self))
	killJob = syscall.Handle(h) // kept open for the life of the process
}

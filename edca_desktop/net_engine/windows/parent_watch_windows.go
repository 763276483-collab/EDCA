//go:build windows

package main

import (
	"log"
	"syscall"
)

const processSynchronize = 0x00100000

// watchParentProcess triggers shutdown as soon as the parent process exits,
// preventing orphaned helper processes on Windows when the parent is terminated.
func watchParentProcess(parentPID int, triggerShutdown func()) {
	if parentPID <= 0 {
		return
	}
	handle, err := syscall.OpenProcess(processSynchronize, false, uint32(parentPID))
	if err != nil {
		log.Printf("parent PID %d unavailable (%v); shutting down helper", parentPID, err)
		triggerShutdown()
		return
	}
	go func() {
		defer syscall.CloseHandle(handle)
		_, _ = syscall.WaitForSingleObject(handle, syscall.INFINITE)
		log.Printf("parent PID %d exited; shutting down helper", parentPID)
		triggerShutdown()
	}()
}

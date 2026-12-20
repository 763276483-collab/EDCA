//go:build !windows

package main

func watchParentProcess(parentPID int, triggerShutdown func()) {
	_ = parentPID
	_ = triggerShutdown
}

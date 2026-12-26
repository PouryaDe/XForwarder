//go:build !linux

package engine

func raiseFileLimit()               {}
func applyBufferProfile(_ string)   {}
func applyKernelTuning(_ string)    {}

//go:build !linux

package forwarder

import "context"

func runIPTablesForwarder(ctx context.Context, _ []Rule) error {
	<-ctx.Done()
	return nil
}

package storage

import (
	"strings"
	"testing"
)

func TestBatchQueryOnlyPollsWebFeeds(t *testing.T) {
	for _, b := range []*BatchBuilder{{}, (&BatchBuilder{}).WithActiveFeeds().WithNextCheckExpired()} {
		if query := b.buildQuery(); !strings.Contains(query, "WHERE "+pollableURL) {
			t.Fatalf("batch query does not skip non-web feeds: %s", query)
		}
	}
}

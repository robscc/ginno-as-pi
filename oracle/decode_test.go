package main

// Oracle test: feed shim-shaped tool_execution_end events through Multica's REAL
// decoder (pkg/agent) and assert the Output the daemon sees still carries the
// "Uploaded … (attachment ID: …)" line the SF daemon greps to attach files.

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/multica-ai/multica/server/pkg/agent"
)

func toolEndShimObject(result string) json.RawMessage {
	// exactly what ginno-pi emits after the schema fix
	b, _ := json.Marshal(map[string]any{"type": "tool_execution_end", "toolCallId": "t1", "toolName": "bash",
		"result": map[string]any{"content": []map[string]any{{"type": "text", "text": result}},
			"structuredContent": map[string]any{"output": result, "truncated": false}}, "isError": false})
	return b
}

func TestShimToolEndObjectKeepsAttachmentLine(t *testing.T) {
	raw := "[exit 0]\n\n--- stderr ---\nUploaded ./咖啡杯.png (attachment ID: 01a22d2a-0158)"
	// the daemon's own event struct + decoder
	var evt struct {
		Type   string          `json:"type"`
		Result json.RawMessage `json:"result"`
	}
	if err := json.Unmarshal(toolEndShimObject(raw), &evt); err != nil {
		t.Fatal(err)
	}
	out := agent.DecodePiResultForTest(evt.Result)
	t.Logf("daemon sees Output=%q", out)
	if !strings.Contains(out, "attachment ID: 01a22d2a-0158") {
		t.Fatalf("attachment line lost in daemon-visible Output: %q", out)
	}
}

func TestShimToolEndLegacyString(t *testing.T) {
	out := agent.DecodePiResultForTest(json.RawMessage(`"[exit 0]\nUploaded x (attachment ID: abc)"`))
	if !strings.Contains(out, "attachment ID: abc") {
		t.Fatalf("string form lost: %q", out)
	}
}

// Multica oracle driver: run ginno-pi through Multica's REAL pi backend and dump
// the Message sequence the daemon would see. This makes the daemon the test
// oracle for shim output instead of hand-written fakes.
//
// Usage: oracle <shim-path> <session.jsonl> <cwd> <mode json|rpc> <prompt-file>
//        [extra shim args...]
// Prints one JSON object: {"status","error","usage","messages":[...]}
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"os"
	"time"

	"github.com/multica-ai/multica/server/pkg/agent"
)

func main() {
	if len(os.Args) < 6 {
		fmt.Fprintln(os.Stderr, "usage: oracle <shim> <session> <cwd> <mode> <prompt-file> [args...]")
		os.Exit(2)
	}
	shim, session, cwd, mode, promptFile := os.Args[1], os.Args[2], os.Args[3], os.Args[4], os.Args[5]
	extra := os.Args[6:]
	model := os.Getenv("ORACLE_MODEL")
	_ = extra // reserved: future CustomArgs passthrough
	promptBytes, err := os.ReadFile(promptFile)
	if err != nil {
		panic(err)
	}
	backend, err := agent.New("pi", agent.Config{ExecutablePath: shim, Logger: slog.New(slog.NewTextHandler(os.Stderr, &slog.HandlerOptions{Level: slog.LevelError}))})
	if err != nil {
		panic(err)
	}
	opts := agent.ExecOptions{Timeout: 120 * time.Second, ResumeSessionID: session, Cwd: cwd, Model: model, SystemPrompt: "sys"}
	if mode == "rpc" {
		opts.EnableTaskSupplement = true
	}
	ctx, cancel := context.WithTimeout(context.Background(), 130*time.Second)
	defer cancel()
	sess, err := backend.Execute(ctx, string(promptBytes), opts)
	if err != nil {
		fmt.Fprintln(os.Stderr, "execute:", err)
		os.Exit(3)
	}
	type out struct {
		Status   string            `json:"status"`
		Error    string            `json:"error"`
		Usage    map[string]any    `json:"usage,omitempty"`
		Messages []map[string]any  `json:"messages"`
	}
	result := out{Messages: []map[string]any{}}
	done := make(chan struct{})
	go func() {
		defer close(done)
		for m := range sess.Messages {
			result.Messages = append(result.Messages, map[string]any{
				"type": string(m.Type), "content": m.Content, "tool": m.Tool,
				"call_id": m.CallID, "output": m.Output, "status": m.Status,
			})
		}
	}()
	select {
	case r, ok := <-sess.Result:
		if !ok {
			result.Status = "no-result"
			break
		}
		result.Status = r.Status
		result.Error = r.Error
		if r.Usage != nil {
			u := map[string]any{}
			for model, tu := range r.Usage {
				u[model] = map[string]int64{"input": tu.InputTokens, "output": tu.OutputTokens,
					"cacheRead": tu.CacheReadTokens, "cacheWrite": tu.CacheWriteTokens}
			}
			result.Usage = u
		}
	case <-ctx.Done():
		result.Status = "timeout"
	}
	<-done
	_ = json.NewEncoder(os.Stdout).Encode(result)
}

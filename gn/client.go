// Package gn connects the Python GN module to a discordgo bot.
// The module runs as a child process, see README.md for the contract.
package gn

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"os/exec"
	"strings"
	"sync"
	"time"
)

const (
	protocol   = 1
	replyLimit = 1 << 20
	maxPause   = 30 * time.Minute
	stableTime = 10 * time.Minute
)

// ErrUnavailable means the module is not running or stopped before it replied.
var ErrUnavailable = errors.New("gn: module unavailable")

// Request is one line sent to the module.
type Request struct {
	ID        string         `json:"request_id"`
	Operation string         `json:"operation"`
	GuildID   string         `json:"guild_id"`
	ChannelID string         `json:"channel_id"`
	UserID    string         `json:"user_id"`
	RoleIDs   []string       `json:"role_ids"`
	Args      map[string]any `json:"args"`
}

// Reply is one line received from the module.
type Reply struct {
	ID       string   `json:"request_id"`
	Code     string   `json:"code"`
	Messages []string `json:"messages"`
	Sources  []string `json:"sources"`
}

type process struct {
	send chan []byte
	done chan struct{}
	stop context.CancelFunc

	// Guarded by Client.mu.
	waiting map[string]chan Reply
	heard   int // replies so far
}

// Client keeps one child process alive and matches replies to requests.
type Client struct {
	dir, python string
	players     string
	readyTime   time.Duration
	pause       time.Duration

	mu   sync.Mutex
	live *process // nil while the module is down
}

func newClient(dir, python string) *Client {
	return &Client{dir: dir, python: python, readyTime: time.Minute, pause: time.Minute}
}

// run restarts the child with a growing pause until ctx ends.
func (c *Client) run(ctx context.Context) {
	pause := c.pause
	for {
		started := time.Now()
		err := c.serve(ctx)
		if ctx.Err() != nil {
			return
		}
		if time.Since(started) >= stableTime {
			pause = c.pause
		}
		log.Printf("gn: module stopped, restart in %s: %v", pause, err)
		select {
		case <-ctx.Done():
			return
		case <-time.After(pause):
		}
		pause = min(pause*2, maxPause)
	}
}

// serve runs the child once.
func (c *Client) serve(ctx context.Context) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	cmd := exec.CommandContext(ctx, c.python, "bridge.py")
	cmd.Dir, cmd.Env, cmd.Stderr = c.dir, childEnv(os.Environ(), c.players), os.Stderr
	cmd.WaitDelay = 5 * time.Second
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return err
	}
	// Not StdoutPipe: Wait must run now to notice an exit while someone else, such as
	// a process behind a Python launcher, still holds the output open.
	stdout, output := io.Pipe()
	cmd.Stdout = output
	if err := cmd.Start(); err != nil {
		return err
	}
	exited := make(chan struct{})
	go func() {
		_ = output.CloseWithError(cmd.Wait())
		close(exited)
	}()
	defer func() {
		cancel()
		_ = stdout.Close()
		<-exited
	}()

	lines := bufio.NewScanner(stdout)
	lines.Buffer(nil, replyLimit+1)
	late := time.AfterFunc(c.readyTime, cancel)
	var hello struct {
		Ready    bool `json:"ready"`
		Protocol int  `json:"protocol"`
	}
	if !lines.Scan() {
		return errors.New("no ready line")
	}
	if err := json.Unmarshal(lines.Bytes(), &hello); err != nil {
		return fmt.Errorf("ready line: %w", err)
	}
	if !late.Stop() || !hello.Ready || hello.Protocol != protocol {
		return fmt.Errorf("not ready or protocol is not %d", protocol)
	}

	p := &process{
		send:    make(chan []byte),
		done:    make(chan struct{}),
		stop:    cancel,
		waiting: map[string]chan Reply{},
	}
	c.setLive(p)
	defer func() {
		c.setLive(nil)
		close(p.done)
	}()
	go func() {
		for {
			select {
			case line := <-p.send:
				if _, err := stdin.Write(line); err != nil {
					cancel()
					return
				}
			case <-ctx.Done():
				return
			}
		}
	}()

	for lines.Scan() {
		var reply Reply
		if err := json.Unmarshal(lines.Bytes(), &reply); err != nil {
			return fmt.Errorf("reply: %w", err)
		}
		c.mu.Lock()
		if reply.ID != "" {
			p.heard++
		}
		if waiter, ok := p.waiting[reply.ID]; ok {
			delete(p.waiting, reply.ID)
			waiter <- reply // buffered, one reply per request
		}
		c.mu.Unlock()
	}
	if err := lines.Err(); err != nil {
		return err
	}
	return errors.New("output closed")
}

func (c *Client) setLive(p *process) {
	c.mu.Lock()
	c.live = p
	c.mu.Unlock()
}

// Do sends a request and waits for its reply, ctx or the end of the child.
func (c *Client) Do(ctx context.Context, req Request) (Reply, error) {
	line, err := json.Marshal(req)
	if err != nil {
		return Reply{}, err
	}
	answer := make(chan Reply, 1)
	c.mu.Lock()
	p := c.live
	if p == nil {
		c.mu.Unlock()
		return Reply{}, ErrUnavailable
	}
	if _, busy := p.waiting[req.ID]; busy {
		c.mu.Unlock()
		return Reply{}, fmt.Errorf("gn: request %s is already running", req.ID)
	}
	p.waiting[req.ID] = answer
	heard := p.heard
	c.mu.Unlock()
	defer func() {
		c.mu.Lock()
		delete(p.waiting, req.ID)
		c.mu.Unlock()
	}()

	send := p.send
	for {
		select {
		case send <- append(line, '\n'):
			send = nil // sent, only wait from now on
		case reply := <-answer:
			return reply, nil
		case <-p.done:
			select {
			case reply := <-answer: // came just before the exit
				return reply, nil
			default:
				return Reply{}, ErrUnavailable
			}
		case <-ctx.Done():
			c.mu.Lock()
			hung := p.heard == heard
			c.mu.Unlock()
			if hung && errors.Is(ctx.Err(), context.DeadlineExceeded) {
				p.stop() // no reply to anyone all this time, start afresh
			}
			return Reply{}, ctx.Err()
		}
	}
}

// childEnv passes GN settings and what Python needs to start. The bot has its own
// secrets under names this package does not know, so everything else is left out.
func childEnv(all []string, players string) []string {
	var env []string
	if os.Getenv("GN_ONLINE") == "" && players != "" {
		env = append(env, "GN_ONLINE="+players)
	}
	for _, pair := range all {
		name, value, _ := strings.Cut(pair, "=")
		name = strings.ToUpper(name)
		switch name {
		case "GN_TOKEN":
			continue
		case "GN_ONLINE":
			if value != "" {
				env = append(env, pair)
			}
		case "PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE",
			"LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR":
			env = append(env, pair)
		default:
			if strings.HasPrefix(name, "GN_") {
				env = append(env, pair)
			}
		}
	}
	return env
}

// Only runs inside the task container. No host accounts or host keys.
package main

import (
	"bytes"
	"crypto/ed25519"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"time"

	"github.com/creack/pty"
	"golang.org/x/crypto/ssh"
)

func main() {
	if len(os.Args) != 3 {
		panic("expected login and public key")
	}
	login := os.Args[1]
	key, _, opts, rest, err := ssh.ParseAuthorizedKey([]byte(os.Args[2]))
	if err != nil || len(opts) > 0 || len(rest) > 0 {
		panic("invalid public key")
	}
	config := &ssh.ServerConfig{MaxAuthTries: 4, PublicKeyCallback: func(c ssh.ConnMetadata, k ssh.PublicKey) (*ssh.Permissions, error) {
		if c.User() != login || !bytes.Equal(k.Marshal(), key.Marshal()) {
			return nil, errors.New("denied")
		}
		return nil, nil
	}}
	_, priv, err := ed25519.GenerateKey(nil)
	if err != nil {
		panic(err)
	}
	signer, err := ssh.NewSignerFromKey(priv)
	if err != nil {
		panic(err)
	}
	config.AddHostKey(signer)
	home := os.Getenv("RH_SANDBOX_HOME")
	if home == "" {
		home = "/tmp/home"
		if err := os.Mkdir(home, 0700); err != nil {
			panic(err)
		}
	} else {
		// Large wheels cannot be unpacked on the 64 MiB tmpfs.
		tmp := home + "/.tmp"
		if err := os.MkdirAll(tmp, 0700); err != nil {
			panic(err)
		}
		os.Setenv("TMPDIR", tmp)
	}
	if err := os.Chdir(home); err != nil {
		panic(err)
	}
	os.Setenv("HOME", home)
	os.Setenv("USER", login)
	os.Setenv("LOGNAME", login)
	listener, err := net.Listen("tcp4", ":2222")
	if err != nil {
		panic(err)
	}
	fmt.Println(ssh.FingerprintSHA256(signer.PublicKey()))
	slots := make(chan struct{}, 16)
	for {
		c, err := listener.Accept()
		if err != nil {
			return
		}
		select {
		case slots <- struct{}{}:
			go func() { defer func() { <-slots }(); serve(c, config) }()
		default:
			c.Close()
		}
	}
}

func serve(c net.Conn, config *ssh.ServerConfig) {
	defer c.Close()
	c.SetDeadline(time.Now().Add(12 * time.Second))
	conn, channels, requests, err := ssh.NewServerConn(c, config)
	if err != nil {
		return
	}
	defer conn.Close()
	c.SetDeadline(time.Time{})
	go ssh.DiscardRequests(requests)
	// One session per connection. Refuse forwarding and extra channels.
	started := false
	for next := range channels {
		if started || next.ChannelType() != "session" {
			next.Reject(ssh.Prohibited, "session only")
			continue
		}
		ch, reqs, err := next.Accept()
		if err != nil {
			return
		}
		started = true
		go session(ch, reqs)
	}
}

func session(ch ssh.Channel, requests <-chan *ssh.Request) {
	defer ch.Close()
	var size *pty.Winsize
	for r := range requests {
		switch r.Type {
		case "pty-req":
			var p struct {
				Term       string
				W, H, X, Y uint32
				Modes      string
			}
			ok := ssh.Unmarshal(r.Payload, &p) == nil && size == nil
			if ok {
				size = &pty.Winsize{Cols: uint16(p.W), Rows: uint16(p.H)}
			}
			r.Reply(ok, nil)
		case "shell", "exec":
			cmd := exec.Command("/bin/bash")
			if r.Type == "exec" {
				var arg struct{ Command string }
				if ssh.Unmarshal(r.Payload, &arg) != nil {
					r.Reply(false, nil)
					return
				}
				cmd = exec.Command("/bin/bash", "-c", arg.Command)
			}
			var master *os.File
			var err error
			if size != nil {
				cmd.Env = append(os.Environ(), "TERM=xterm-256color")
				master, err = pty.StartWithSize(cmd, size)
			} else {
				cmd.Stdout = ch
				cmd.Stderr = ch.Stderr()
				var input io.WriteCloser
				input, err = cmd.StdinPipe()
				if err == nil {
					err = cmd.Start()
				}
				if err == nil {
					go func() { defer input.Close(); io.Copy(input, ch) }()
				}
			}
			r.Reply(err == nil, nil)
			if err != nil {
				return
			}
			if master != nil {
				defer master.Close()
				go io.Copy(master, ch)
			}
			go func() {
				for q := range requests {
					var p struct{ W, H, X, Y uint32 }
					ok := master != nil && q.Type == "window-change" && ssh.Unmarshal(q.Payload, &p) == nil
					if ok {
						pty.Setsize(master, &pty.Winsize{Cols: uint16(p.W), Rows: uint16(p.H)})
					}
					q.Reply(ok, nil)
				}
				cmd.Process.Kill()
			}()
			if master != nil {
				io.Copy(ch, master)
			}
			cmd.Wait()
			ch.SendRequest("exit-status", false, ssh.Marshal(struct{ Code uint32 }{uint32(cmd.ProcessState.ExitCode())}))
			return
		default:
			r.Reply(false, nil)
		}
	}
}

package main

import (
	"encoding/csv"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// The inventory: every file under the tree, walked once per session. It is
// handed to the server as an es.exe-style CSV (so Everything is not needed),
// and kept here for the GUI's trees.

type Dir struct {
	Parent   int
	Name     string
	Path     string // forward slashes, as the server stores it
	Children []int
	Files    int
	Bytes    int64
	TotFiles int
	TotBytes int64
}

type File struct {
	Dir   int
	Name  string
	Size  int64
	Mtime time.Time
	Ctime time.Time
}

type Inventory struct {
	Root  string // as given, OS form
	Dirs  []*Dir
	Files []File
	byKey map[string]int // lowercased slash path -> file index
	dirOf map[string]int // lowercased slash path -> dir index
}

func normPath(p string) string { return strings.TrimRight(filepath.ToSlash(p), "/") }
func pathKey(p string) string  { return strings.ToLower(normPath(p)) }

func scanTree(root string, progress func(files int)) (*Inventory, error) {
	root = filepath.Clean(root)
	inv := &Inventory{Root: root, byKey: map[string]int{}, dirOf: map[string]int{}}
	inv.Dirs = append(inv.Dirs, &Dir{Parent: -1, Name: filepath.Base(root), Path: normPath(root)})
	inv.dirOf[pathKey(root)] = 0
	last := time.Now()
	err := filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			if p == root {
				return err
			}
			return nil // unreadable folder: skip it, as Everything would show nothing there
		}
		if p == root {
			return nil
		}
		if d.Type()&fs.ModeSymlink != 0 || d.Type()&fs.ModeIrregular != 0 {
			if d.IsDir() {
				return fs.SkipDir
			}
			return nil
		}
		parent := inv.dirOf[pathKey(filepath.Dir(p))]
		if d.IsDir() {
			info, err := d.Info()
			if err == nil {
				if a, ok := info.Sys().(*syscall.Win32FileAttributeData); ok &&
					a.FileAttributes&syscall.FILE_ATTRIBUTE_REPARSE_POINT != 0 {
					return fs.SkipDir // junctions lead outside the tree, or round in circles
				}
			}
			id := len(inv.Dirs)
			inv.Dirs = append(inv.Dirs, &Dir{Parent: parent, Name: d.Name(), Path: normPath(p)})
			inv.Dirs[parent].Children = append(inv.Dirs[parent].Children, id)
			inv.dirOf[pathKey(p)] = id
			return nil
		}
		info, err := d.Info()
		if err != nil {
			return nil
		}
		f := File{Dir: parent, Name: d.Name(), Size: info.Size(), Mtime: info.ModTime()}
		if a, ok := info.Sys().(*syscall.Win32FileAttributeData); ok {
			f.Ctime = time.Unix(0, a.CreationTime.Nanoseconds())
		}
		inv.byKey[pathKey(p)] = len(inv.Files)
		inv.Files = append(inv.Files, f)
		if progress != nil && time.Since(last) > 250*time.Millisecond {
			progress(len(inv.Files))
			last = time.Now()
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	for _, f := range inv.Files {
		inv.Dirs[f.Dir].Files++
		inv.Dirs[f.Dir].Bytes += f.Size
	}
	// Children were appended after parents, so a reverse pass sums subtrees.
	for i := len(inv.Dirs) - 1; i >= 0; i-- {
		d := inv.Dirs[i]
		d.TotFiles += d.Files
		d.TotBytes += d.Bytes
		if d.Parent >= 0 {
			inv.Dirs[d.Parent].TotFiles += d.TotFiles
			inv.Dirs[d.Parent].TotBytes += d.TotBytes
		}
		sort.Slice(d.Children, func(a, b int) bool {
			return strings.ToLower(inv.Dirs[d.Children[a]].Name) < strings.ToLower(inv.Dirs[d.Children[b]].Name)
		})
	}
	return inv, nil
}

func (inv *Inventory) FilePath(i int) string {
	f := inv.Files[i]
	return inv.Dirs[f.Dir].Path + "/" + f.Name
}

// WriteCSV writes the inventory in the shape es.exe exports, which the
// server's ingest command reads.
func (inv *Inventory) WriteCSV(dest string) error {
	fh, err := os.Create(dest)
	if err != nil {
		return err
	}
	defer fh.Close()
	fh.WriteString("\xef\xbb\xbf")
	w := csv.NewWriter(fh)
	w.Write([]string{"Filename", "Size", "Date Modified", "Date Created"})
	const layout = "2006-01-02T15:04:05"
	for i, f := range inv.Files {
		ct := ""
		if !f.Ctime.IsZero() {
			ct = f.Ctime.Format(layout)
		}
		w.Write([]string{filepath.FromSlash(inv.FilePath(i)), strconv.FormatInt(f.Size, 10),
			f.Mtime.Format(layout), ct})
	}
	w.Flush()
	return w.Error()
}

// DirFor finds the folder a server path (or pattern prefix) refers to: the
// deepest known folder at or above it.
func (inv *Inventory) DirFor(p string) int {
	k := pathKey(p)
	for {
		if id, ok := inv.dirOf[k]; ok {
			return id
		}
		parent := path.Dir(k)
		if parent == k || parent == "." || parent == "/" {
			return 0
		}
		k = parent
	}
}

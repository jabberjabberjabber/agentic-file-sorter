package main

import (
	"encoding/json"
	"path"
	"sort"
	"strings"
)

// The plan as the GUI draws it: where every file is going, from the rules
// the server reports (ui_plan). Destinations are computed the way the
// server's export does: <rule destination>/<path below the rule's base>.

type Rule struct {
	ID       int    `json:"id"`
	Match    string `json:"match"`
	Dest     string `json:"dest"`
	Expanded string `json:"expanded"`
	Base     string `json:"base"`
	Why      string `json:"why"`
	Priority int    `json:"priority"`
	Files    int    `json:"files"`
	Bytes    int64  `json:"bytes"`
}

type PlanNode struct {
	Parent   int            `json:"p"`
	Name     string         `json:"n"`
	Files    int            `json:"f"` // whole subtree
	Bytes    int64          `json:"b"` // whole subtree
	Direct   int            `json:"d"` // files directly here
	Rules    map[int]int    `json:"r"` // rule -> files directly here
	Sources  map[int]int    `json:"s"` // source folder -> files directly here
	Children []int          `json:"c"`
	byName   map[string]int `json:"-"`
}

type Plan struct {
	Rules    []Rule            `json:"rules"`
	Aliases  map[string]string `json:"aliases"`
	Assigned []int             `json:"assigned"` // per source folder: files placed, whole subtree
	Going    []int             `json:"going"`    // per source folder: proposed node most of it goes to (-1 none)
	GoingN   []int             `json:"going_n"`  // files of the folder's subtree going there
	Nodes    []*PlanNode       `json:"nodes"`    // proposed tree; node 0 is the root
	Placed   int               `json:"placed"`
	Total    int               `json:"total"`
	Unknown  int               `json:"unknown"` // server paths not in this scan
}

func buildPlan(inv *Inventory, raw string) (*Plan, error) {
	var in struct {
		Rules   []Rule            `json:"rules"`
		Files   [][2]any          `json:"files"`
		Aliases map[string]string `json:"aliases"`
	}
	if err := json.Unmarshal([]byte(raw), &in); err != nil {
		return nil, err
	}
	p := &Plan{Rules: in.Rules, Aliases: in.Aliases, Total: len(inv.Files)}
	byID := map[int]int{}
	for i, r := range p.Rules {
		byID[r.ID] = i
	}
	p.Nodes = []*PlanNode{{Parent: -1, Name: "", byName: map[string]int{}}}
	child := func(parent int, name string) int {
		n := p.Nodes[parent]
		if id, ok := n.byName[strings.ToLower(name)]; ok {
			return id
		}
		id := len(p.Nodes)
		p.Nodes = append(p.Nodes, &PlanNode{Parent: parent, Name: name, byName: map[string]int{}})
		n.byName[strings.ToLower(name)] = id
		n.Children = append(n.Children, id)
		return id
	}
	nodeFor := func(folder string) int {
		id := 0
		for _, part := range strings.Split(folder, "/") {
			if part != "" {
				id = child(id, part)
			}
		}
		return id
	}

	dirNode := make([]map[int]int, len(inv.Dirs)) // source folder -> proposed folder -> files
	placed := make([]bool, len(inv.Files))
	for _, row := range in.Files {
		pth, _ := row[0].(string)
		rid, _ := row[1].(float64)
		fi, ok := inv.byKey[pathKey(pth)]
		if !ok {
			p.Unknown++
			continue
		}
		ri, ok := byID[int(rid)]
		if !ok {
			continue
		}
		r := &p.Rules[ri]
		rel := path.Base(pth)
		if len(pth) > len(r.Base)+1 && strings.EqualFold(pth[:len(r.Base)], r.Base) {
			rel = pth[len(r.Base)+1:]
		}
		dest := strings.Trim(r.Expanded, "/") + "/" + rel
		nid := nodeFor(path.Dir(dest))
		f := inv.Files[fi]
		n := p.Nodes[nid]
		n.Direct++
		if n.Rules == nil {
			n.Rules, n.Sources = map[int]int{}, map[int]int{}
		}
		n.Rules[r.ID]++
		n.Sources[f.Dir]++
		r.Files++
		r.Bytes += f.Size
		for id := nid; id >= 0; id = p.Nodes[id].Parent {
			p.Nodes[id].Files++
			p.Nodes[id].Bytes += f.Size
		}
		if dirNode[f.Dir] == nil {
			dirNode[f.Dir] = map[int]int{}
		}
		// Credit the top two levels of the destination: "Documents/Manuals"
		// says where a folder is going better than its deepest leaf does.
		dirNode[f.Dir][topNode(p, nid)]++
		placed[fi] = true
		p.Placed++
	}

	// Per source folder: placed count over the subtree, and where most of it goes.
	p.Assigned = make([]int, len(inv.Dirs))
	going := make([]map[int]int, len(inv.Dirs))
	for fi, ok := range placed {
		if ok {
			p.Assigned[inv.Files[fi].Dir]++
		}
	}
	for i := len(inv.Dirs) - 1; i >= 0; i-- {
		d := inv.Dirs[i]
		if going[i] == nil {
			going[i] = map[int]int{}
		}
		for k, v := range dirNode[i] {
			going[i][k] += v
		}
		if d.Parent >= 0 {
			p.Assigned[d.Parent] += p.Assigned[i]
			if going[d.Parent] == nil {
				going[d.Parent] = map[int]int{}
			}
			for k, v := range going[i] {
				going[d.Parent][k] += v
			}
		}
	}
	p.Going = make([]int, len(inv.Dirs))
	p.GoingN = make([]int, len(inv.Dirs))
	for i, g := range going {
		best, bn := -1, 0
		for k, v := range g {
			if v > bn || (v == bn && k < best) {
				best, bn = k, v
			}
		}
		p.Going[i], p.GoingN[i] = best, bn
	}
	for _, n := range p.Nodes {
		sort.Slice(n.Children, func(a, b int) bool {
			return strings.ToLower(p.Nodes[n.Children[a]].Name) < strings.ToLower(p.Nodes[n.Children[b]].Name)
		})
	}
	return p, nil
}

func topNode(p *Plan, id int) int {
	var chain []int
	for ; id > 0; id = p.Nodes[id].Parent {
		chain = append(chain, id)
	}
	if len(chain) == 0 {
		return 0
	}
	if len(chain) >= 2 {
		return chain[len(chain)-2]
	}
	return chain[len(chain)-1]
}

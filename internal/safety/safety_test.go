package safety

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/davideneco/benchsuite-go/internal/executil"
)

func TestCheckWriteTargetFailClosedAndOSDiskProtection(t *testing.T) {
	tmp := t.TempDir()

	// 1. Fail-closed : /proc/mounts sans source /dev (ex. overlay / ZFS) => DOIT bloquer /dev/sdb
	overlayMounts := filepath.Join(tmp, "mounts_overlay")
	_ = os.WriteFile(overlayMounts, []byte("overlay / overlay rw 0 0\n"), 0644)
	chk := CheckWriteTarget("/dev/sdb", true, overlayMounts, tmp)
	if chk.Status != "block" {
		t.Fatalf("attendu block sur racine overlay sans /dev, reçu %+v", chk)
	}

	// 2. Fail-closed : fichier mounts inexistant => DOIT bloquer /dev/sdb
	chkMissing := CheckWriteTarget("/dev/sdb", true, filepath.Join(tmp, "inexistant"), tmp)
	if chkMissing.Status != "block" {
		t.Fatalf("attendu block sur erreur lecture mounts, reçu %+v", chkMissing)
	}

	// 3. Disque OS détecté (/dev/nvme0n1p2 monté sur /) et /dev/sda1 monté sur /data :
	//    - /dev/nvme0n1 -> BLOQUÉ (disque OS)
	//    - /dev/sda     -> BLOQUÉ (partition montée)
	//    - /dev/sdb     -> OK (disque libre non monté)
	realMounts := filepath.Join(tmp, "mounts_real")
	_ = os.WriteFile(realMounts, []byte(
		"/dev/nvme0n1p2 / ext4 rw 0 0\n"+
			"/dev/sda1 /data xfs rw 0 0\n",
	), 0644)

	if c := CheckWriteTarget("/dev/nvme0n1", true, realMounts, tmp); c.Status != "block" {
		t.Fatalf("attendu block sur disque OS /dev/nvme0n1, reçu %+v", c)
	}
	if c := CheckWriteTarget("/dev/sda", true, realMounts, tmp); c.Status != "block" {
		t.Fatalf("attendu block sur disque monté /dev/sda, reçu %+v", c)
	}
	if c := CheckWriteTarget("/dev/sdb", true, realMounts, tmp); c.Status != "ok" {
		t.Fatalf("attendu ok sur disque libre /dev/sdb, reçu %+v", c)
	}
	// Mode lecture seule autorisé même sur disque OS
	if c := CheckWriteTarget("/dev/nvme0n1", false, realMounts, tmp); c.Status != "ok" {
		t.Fatalf("attendu ok en lecture seule, reçu %+v", c)
	}
}

func TestPrivilegedBinaryWhitelistBlocksArbitraryCommands(t *testing.T) {
	res := executil.RunPrivileged(context.Background(), 2*time.Second, "bash", "-c", "id")
	if res.Err == nil || res.ExitCode == 0 {
		t.Fatalf("bash ne doit jamais être autorisé en mode privilégié, reçu %+v", res)
	}
}

"""Render the 3D-slit tape mesh (slit_tape.mesh from export_mesh.edp) to PNGs.
Regions: 1 Cu shell, 2 Ag bottom, 3 Hastelloy, 4 buffer, 5 REBCO, 6 Ag top, 7 slit."""
import sys, numpy as np, matplotlib
matplotlib.use("Agg"); import matplotlib.pyplot as plt
from matplotlib.collections import PolyCollection

def read_medit(path):
    L = open(path).read().split("\n"); i = 0; V = T = None
    while i < len(L):
        k = L[i].strip()
        if k == "Vertices":
            n = int(L[i+1]); V = np.loadtxt(L[i+2:i+2+n]); i += 2+n; continue
        if k == "Tetrahedra":
            n = int(L[i+1]); T = np.loadtxt(L[i+2:i+2+n], dtype=int); i += 2+n; continue
        i += 1
    return V[:, :3], T[:, :4]-1, T[:, 4]

V, T, R = read_medit(sys.argv[1] if len(sys.argv) > 1 else "slit_tape.mesh")
out = sys.argv[2] if len(sys.argv) > 2 else "freefem_slit_tape"
names = {1: "Cu shell", 2: "Ag bottom", 3: "Hastelloy", 4: "buffer", 5: "REBCO", 6: "Ag top", 7: "slit"}
cols = {1: "#d08a3c", 2: "#b8b8b8", 3: "#6b7a8f", 4: "#e8d36b", 5: "#2f6db5", 6: "#9e9e9e", 7: "#d1342f"}
C = V[T].mean(1)  # tet centroids

fig, ax = plt.subplots(3, 1, figsize=(11, 11))
# 1. top view (x-z): which tets are slit vs conductor, one per x-z cell column
m = R == 7
ax[0].scatter(C[~m, 0]*1e3, C[~m, 2]*1e3, s=0.2, c="#bbbbbb")
ax[0].scatter(C[m, 0]*1e3, C[m, 2]*1e3, s=0.6, c=cols[7], label="slit (5 µm, x=10–190 mm)")
ax[0].set(xlabel="x along tape (mm)", ylabel="z across width (mm)", title="Top view: tet centroids (grey = conductor, red = slit)")
ax[0].legend(loc="upper right", markerscale=10)
# 2/3. cross-section y-z: tets in one x-slab at mid-length, projected faces
def section(a, x0, zlim, ttl):
    xs = np.unique(np.round(V[:, 0], 9)); k = np.searchsorted(xs, x0); lo, hi = xs[k-1], xs[k]
    sel = np.all((V[T][:, :, 0] >= lo-1e-12) & (V[T][:, :, 0] <= hi+1e-12), axis=1)
    polys, fc = [], []
    for t, r in zip(T[sel], R[sel]):
        P = V[t][:, [2, 1]]*np.array([1e3, 1e6])
        for f in ([0, 1, 2], [0, 1, 3], [0, 2, 3], [1, 2, 3]):
            polys.append(P[f]); fc.append(cols[r])
    a.add_collection(PolyCollection(polys, facecolors=fc, edgecolors="k", linewidths=0.15))
    a.set(xlim=zlim, ylim=(-2, 98), xlabel="z across width (mm)", ylabel="y thickness (µm)", title=ttl)
    for r in names: a.plot([], [], "s", c=cols[r], label=names[r])
    a.legend(ncol=7, fontsize=7, loc="upper center", bbox_to_anchor=(0.5, -0.18))
section(ax[1], 0.10, (-0.2, 12.2), "Cross-section at x = 100 mm (full width; y not to scale)")
section(ax[2], 0.10, (5.95, 6.05), "Zoom on slit at x = 100 mm (z = 5.95–6.05 mm)")
fig.tight_layout(); fig.savefig(out+".png", dpi=130)
print("wrote", out+".png", "| vertices", len(V), "tets", len(T), {names[r]: int((R == r).sum()) for r in names})

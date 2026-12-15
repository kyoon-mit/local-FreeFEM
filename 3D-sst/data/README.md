# 3D-sst/data

`sst_icw_robinson.txt`: self-field Ic per width and n-value vs temperature for
SST "High Field Low Temperature" 4 mm REBCO tape. Columns: T (K), Ic/w (A/cm), n.
Sorted by T ascending. 17 rows.

Source: Wimbush, Strickland, Pantoja (2017), "Critical current characterisation of
Shanghai Superconductor High Field Low Temperature 2G HTS superconducting wire",
figshare, doi:10.6084/m9.figshare.5331145.v3, file `0T_temperature_dependence.xlsx`.
Measured on a 0.5 mm x 5 mm bridge (sample SC8631244-3-2), fit
V = V0 + V1*I + Vc*(I/Ic)^n, Vc = 0.5 uV over 5 mm (E0 = 1e-4 V/m).

The deck uses only the SHAPE Ic(T)/Ic(77 K) from this table. The magnitude is
set from Xu et al. 2026 (see ../README.md).

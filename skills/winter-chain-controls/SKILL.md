---
name: winter-chain-controls
description: Explain California chain-control levels (R1/R2/R3), what they mean for a given vehicle (2WD/RWD/AWD, tire type), and how Scout reports them. Use when interpreting chain controls or deciding whether a car can legally and safely pass.
---
# Chain controls (Caltrans)

- **R1**: chains or traction devices required on the drive axle. Exceptions:
  - passenger vehicles and light trucks with snow tires on at least two drive wheels
  - 4WD/AWD vehicles with snow tires on all four wheels
- **R2**: chains required on all vehicles **except** 4WD/AWD with snow tires on all four wheels. Those must still carry chains.
- **R3**: chains on **all** vehicles, no exceptions. Often a step before closure.
- **Traffic held (HT in Scout)**: traffic is stopped at a checkpoint.

**Rear-wheel-drive cars**, such as a Model 3 RWD, are 2WD:
- At R2 they need chains on the drive (rear) wheels.
- Many cars, including some Teslas, have limited clearance for chains. Check the owner's manual for approved low-profile traction devices **before** the trip.
- Without approved chains, R2 is a hard no-go.

How Scout reports chain controls:
- `route_status` gives the worst level along the route.
- `road_conditions` lists each checkpoint with its route mile.
- `camera_frames` and `camera_snapshot` print the nearest **OFFICIAL** level next to every camera.
- `UNKNOWN` means the Caltrans feed failed. It never means "clear".
- Live chain controls count in `best_departure` scores only when your ETA is within 8 h. For later ETAs, rely on the forecast and recheck.

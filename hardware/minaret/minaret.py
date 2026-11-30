"""Bilâl enclosure in millimeters. Run with Python, manifold3d and trimesh."""

from math import cos, pi, sin
from pathlib import Path

import manifold3d as cad
import trimesh


SEGMENTS = 160
PLINTH_RISE = 5.8
PLINTH_HEIGHT = 8.4 + PLINTH_RISE
BODY_SEAT = 6.0
DOME_SEAT = 131.2
LANTERN_BOTTOM = 100.8
BOARD_TOP = 76.0
BOARD_BACK = -1.8
BOARD_SHIFT = -4.0
CASE_SCREWS = [(3.5, 19.5), (5.0, -19.0)]
LID_SCREWS = [(0, -32.5), (0, 32.5)]
SHELF_SCREWS = [(-32, 0), (32, 0)]
WEIGHT_CENTERS = [(x, y) for x in (-16, 16) for y in (-16, 16)]


def section(points):
    return cad.CrossSection([points], cad.FillRule.EvenOdd)


def lathe(points):
    return section(points).revolve(SEGMENTS)


def cylinder(radius, bottom, top, x=0, y=0, sides=64):
    return cad.Manifold.cylinder(top - bottom, radius, circular_segments=sides).translate(
        (x, y, bottom)
    )


def box(x1, x2, y1, y2, z1, z2):
    return cad.Manifold.cube((x2 - x1, y2 - y1, z2 - z1)).translate((x1, y1, z1))


def radial_cut(outline, start, end, angle=0):
    # The outline is drawn in tangential distance and height.
    tool = section(outline).extrude(end - start)
    tool = tool.transform(((0, 0, 1, start), (1, 0, 0, 0), (0, 1, 0, 0)))
    return tool.rotate((0, 0, angle))


def arch(half_width, sill, spring):
    curve = [
        (half_width * cos(i * pi / 32), spring + half_width * sin(i * pi / 32))
        for i in range(33)
    ]
    return [(-half_width, sill), (half_width, sill), *curve]



def cable_passage(bottom, top):
    return cad.Manifold.batch_hull([
        cylinder(2.0, bottom, top, x, y)
        for x in (-5.75, 5.75) for y in (-3.0, 3.0)
    ])


def cable_groove():
    # A pitched roof bridges the cable route while preserving the ballast floor.
    centerline = [(0, 0), (17, 0), (43, 15)]
    cuts = []
    for a, b in zip(centerline, centerline[1:]):
        sides = cad.Manifold.batch_hull([cylinder(4.25, -0.5, 3.16, *p) for p in (a, b)])
        roof = cad.Manifold.cylinder(3.55, 4.25, 0.70, 64)
        cap = cad.Manifold.batch_hull([roof.translate((*p, 3.15)) for p in (a, b)])
        cuts.append(sides + cap)
    return cad.Manifold.batch_boolean(cuts, cad.OpType.Add)


def plinth():
    foot = lathe([(0, 0), (40.6, 0), (41.8, 0.6), (42.8, 1.6),
                  (43.2, 2.8), (43.2, 6.9 + PLINTH_RISE),
                  (42.9, 7.8 + PLINTH_RISE), (42.4, PLINTH_HEIGHT), (0, PLINTH_HEIGHT)])
    for x, y in WEIGHT_CENTERS:
        foot -= cylinder(13.45, 2.0 + PLINTH_RISE, PLINTH_HEIGHT + 1, x, y, 96)
    for x, y in SHELF_SCREWS:
        foot -= cylinder(2.3, -1, PLINTH_HEIGHT + 1, x, y)
        foot -= cylinder(4.75, 4.6 + PLINTH_RISE, PLINTH_HEIGHT + 1, x, y)
    for x, y in LID_SCREWS:
        foot -= cylinder(1.7, -1, PLINTH_HEIGHT + 1, x, y)
        # A bottom-loaded M3 nut bears against a printed shoulder.
        foot -= cylinder(5.8 / (2 * cos(pi / 6)), -1, 3.9 + PLINTH_RISE, x, y, 6)
    return foot - cable_passage(-1, PLINTH_HEIGHT + 1) - cable_groove()


def carrier():
    base = lathe([(0, 0), (42.4, 0), (42.6, 0.45), (42.35, 1.15),
                  (41.55, 1.95), (40.25, 2.55), (38.9, 2.8), (26.9, 2.8),
                  (26.25, 3.05), (25.9, 3.75), (25.9, BODY_SEAT), (0, BODY_SEAT)])
    lip = lathe([(21.25, BODY_SEAT - 0.2), (22.85, BODY_SEAT - 0.2),
                 (22.85, 7.8), (22.55, 8.2), (21.25, 8.2)])
    base += lip ^ box(-24, 24, -7.5, 7.5, 5.5, 9)
    for x, y in LID_SCREWS:
        base -= cylinder(1.7, -1, 4, x, y)
        sink = cad.Manifold.cylinder(1.65, 1.7, 3.35, 64)
        base -= sink.translate((x, y, 1.15))
    for x, y in CASE_SCREWS:
        base -= cylinder(1.45, -1, 7, x, y) + cylinder(2.75, -1, 2.2, x, y)

    receiver = box(-4.8, 4.8, 7.8, 14.6, 5.8, 15.2)
    receiver -= box(-3.7, 3.7, 9.2, 13.2, 6.5, 15.5)
    base += receiver
    base += box(-14.7, 14.7, -9.6, -6.2, 5.8, 11).translate((BOARD_SHIFT, 0, 0))
    for x in (-11.5, 11.5):
        rail = box(x - 3.2, x + 3.2, -9.6, -6.0, 5.8, 75.8)
        rail += box(x - 1.5, x + 1.5, -11.8, -8.8, 5.8, 73)
        for z in (BOARD_TOP - 61.5, BOARD_TOP - 3.5):
            rear = box(x - 2.7, x + 2.7, -6.25, -6.0, z - 6.7, z - 2.0)
            pad = cad.Manifold.cylinder(4.4, 2.85, circular_segments=48)
            pad = pad.rotate((90, 0, 0)).translate((x, BOARD_BACK, z))
            rail += cad.Manifold.batch_hull([rear, pad])
            pilot = cad.Manifold.cylinder(9.0, 1.05, circular_segments=40)
            rail -= pilot.rotate((90, 0, 0)).translate((x, BOARD_BACK + 0.1, z))
        base += rail.translate((BOARD_SHIFT, 0, 0))
    return base - cable_passage(-1, 6.2)


def tower():
    outside = [(25.9, 6), (26.05, 7.5), (26.08, 9.5), (25.96, 14),
               (23.60, 79), (23.50, 83.0), (23.8, 84), (24.8, 85.2),
               (28.6, 88.9), (30.0, 90.4), (30.85, 91.8), (31.45, 93.4),
               (31.66, 95), (31.52, 96.6), (30.98, 98.2), (30.00, 99.7),
               (28.65, 100.7), (26.7, 101.55), (24.4, 101.95), (21.9, 102.1),
               (21.75, 118.7), (22.05, 119.25), (23.2, 120.4),
               (25.45, 122.65), (26.5, 124.0), (27.03, 125.35),
               (27.20, 126.6), (26.95, 128), (26.25, 129.25),
               (25.15, 130.15), (23.5, 130.92), (22.0, DOME_SEAT),
               (19.85, DOME_SEAT), (19.85, 135.2)]
    inside = [(18.9, 135.2), (17.65, 133.85), (17.65, 130.2), (18.9, 126.6),
              (19.05, 119), (19.05, 101.5), (20.65, 93), (21.1, 80),
              (23.2, 14), (23.2, BODY_SEAT)]
    wall = lathe(outside + inside)
    envelope = lathe([(0, 6), (25.9, 6), (26.05, 7.5), (26.05, 16), (0, 16)])
    for x, y in CASE_SCREWS:
        anchor = cylinder(2.5, BODY_SEAT, 15.0, x, 23.6 if y > 0 else -23.6)
        boss = cylinder(3.55, BODY_SEAT, 15.0, x, y)
        wall += cad.Manifold.batch_hull([boss, anchor]) ^ envelope
        wall -= cylinder(1.05, BODY_SEAT - 1, 13.2, x, y)
    for angle in (154, 169, 184, 199):
        wall -= radial_cut(arch(1.55, 11, 21), 17, 30, angle)
    for angle in range(0, 360, 45):
        wall -= radial_cut(arch(4.9, 102.75, 114.6), 15, 29, angle)
    return wall


def window_liner():
    return lathe([(13.8, LANTERN_BOTTOM), (15.35, LANTERN_BOTTOM),
                  (15.35, 131.3), (17.65, 133.85), (18.9, 135.2),
                  (19.0, 135.4), (19.0, 136.4), (16.8, 136.4),
                  (13.8, 133.0)])


def led_stand():
    mast = box(-3.5, 3.5, 9.45, 12.95, 6.8, 96.5)
    arm = cad.Manifold.batch_hull([box(-3.5, 3.5, 9.45, 12.95, 91.5, 96.5),
                                  box(-3.5, 3.5, 0, 3.4, 102, 105.1)])
    holder = cylinder(4.9, 101, 105.1) ^ box(-3.5, 3.5, -5, 5, 100, 106)
    stand = mast + arm + holder
    return stand - cylinder(2.7, 100.4, 106) - cylinder(3.35, 96.3, 102.75)


def dome():
    outside = [(21.75, DOME_SEAT), (22.5, 132.4), (23.28, 134.1),
               (23.84, 136.1), (24.08, 138.2), (24.03, 140.3),
               (23.68, 142.6), (23.02, 144.8), (22.0, 147.0),
               (20.65, 149.2), (18.95, 151.45), (16.95, 153.7),
               (14.6, 156.0), (12.2, 158.3), (9.9, 160.6),
               (7.8, 163), (6.0, 165.5), (4.72, 167.9), (3.85, 170.1),
               (3.28, 172.4), (2.90, 174), (2.42, 174.9),
               (1.65, 175.45), (0.78, 175.7), (0, 175.75)]
    inside = [(0, 166.4), (3.4, 163.0), (5.7, 160.3), (8.8, 157.0),
              (12.2, 153.6), (15.5, 150.15), (18.0, 147.1),
              (19.6, 144.2), (20.4, 141.2), (20.45, 138.4),
              (20.35, 137), (20.35, 132.0), (20.65, DOME_SEAT)]
    return lathe(outside + inside)


def parts():
    # The second value places each upright print back into the assembled model.
    flat_stand = led_stand().rotate((0, 90, 0)).translate((-6.8, -4, 3.5))
    return {
        "01-weight-plinth": (plinth(), 0),
        "02-base-and-pi-carrier": (carrier(), PLINTH_HEIGHT),
        "03-arched-tower": (tower().translate((0, 0, -BODY_SEAT)), PLINTH_HEIGHT + BODY_SEAT),
        "04-amber-window-liner": (window_liner().translate((0, 0, -LANTERN_BOTTOM)),
                                  PLINTH_HEIGHT + LANTERN_BOTTOM),
        "05-mint-dome": (dome().translate((0, 0, -DOME_SEAT)), PLINTH_HEIGHT + DOME_SEAT),
        "06-led-stand": (flat_stand, 0),
    }


if __name__ == "__main__":
    directory = Path(__file__).resolve().parent
    for name, (part, _) in parts().items():
        if part.status() != cad.Error.NoError or len(part.decompose()) != 1:
            raise ValueError(f"Invalid solid: {name}")
        # Remove submicron slivers at coplanar joints before converting to STL floats.
        surface = part.simplify(0.00001).to_mesh()
        mesh = trimesh.Trimesh(surface.vert_properties[:, :3], surface.tri_verts, process=True)
        if not mesh.is_volume or abs(mesh.bounds[0, 2]) > 0.001:
            raise ValueError(f"Invalid print orientation or surface: {name}")
        mesh.export(directory / f"{name}.stl")

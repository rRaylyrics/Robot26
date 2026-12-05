"""Rigid pose algebra for explicitly calibrated policy/native coordinates (XYZ/XYZW)."""
import math


def pose(value):
    if not isinstance(value, (list, tuple)) or len(value) != 7:
        raise ValueError('pose requires seven XYZ/XYZW numbers')
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in value):
        raise ValueError('pose requires finite numbers')
    length = math.hypot(*value[3:])
    if length < 1e-12:
        raise ValueError('pose requires a nonzero quaternion')
    return [*value[:3], *(v / length for v in value[3:])]


def multiply(a, b):
    x,y,z,w = a; X,Y,Z,W = b
    return [w*X+x*W+y*Z-z*Y, w*Y-x*Z+y*W+z*X,
            w*Z+x*Y-y*X+z*W, w*W-x*X-y*Y-z*Z]


def rotate(q, v):
    return multiply(multiply(q, [*v, 0]), [-q[0], -q[1], -q[2], q[3]])[:3]


def compose(a, b):
    a, b = pose(a), pose(b)
    translated = rotate(a[3:], b[:3])
    return pose([*(a[i]+translated[i] for i in range(3)), *multiply(a[3:], b[3:])])


def inverse(a):
    a = pose(a)
    q = [-a[3], -a[4], -a[5], a[6]]
    return [*rotate(q, [-v for v in a[:3]]), *q]


def errors(a, b):
    a, b = pose(a), pose(b)
    dot = min(1., abs(sum(x*y for x,y in zip(a[3:], b[3:]))))
    return math.dist(a[:3], b[:3]), 2*math.acos(dot)


def euler(value):
    x,y,z,w = pose(value)[3:]
    return [math.atan2(2*(w*x+y*z), 1-2*(x*x+y*y)),
            math.asin(max(-1., min(1., 2*(w*y-z*x)))),
            math.atan2(2*(w*z+x*y), 1-2*(y*y+z*z))]


def matrix(value):
    """Row-major T_parent_child, column vectors, metres."""
    p = pose(value)
    x,y,z,w = p[3:]
    return [[1-2*(y*y+z*z), 2*(x*y-z*w), 2*(x*z+y*w), p[0]],
            [2*(x*y+z*w), 1-2*(x*x+z*z), 2*(y*z-x*w), p[1]],
            [2*(x*z-y*w), 2*(y*z+x*w), 1-2*(x*x+y*y), p[2]],
            [0,0,0,1]]


def from_matrix(value):
    """Reject nonrigid transforms rather than silently normalizing a bad frame."""
    if isinstance(value, (list, tuple)) and len(value) == 16:
        value = [value[i:i+4] for i in range(0,16,4)]
    if (not isinstance(value, (list, tuple)) or len(value) != 4 or
            any(not isinstance(row, (list, tuple)) or len(row) != 4 for row in value) or
            any(isinstance(v,bool) or not isinstance(v,(float,int)) or not math.isfinite(v)
                for row in value for v in row)):
        raise ValueError('transform requires a finite 4x4 matrix')
    r = value
    if any(abs(a-b)>1e-6 for a,b in zip(r[3], [0,0,0,1])):
        raise ValueError('invalid homogeneous transform bottom row')
    for i in range(3):
        for j in range(3):
            if abs(sum(r[i][k]*r[j][k] for k in range(3)) - (i==j)) > 1e-5:
                raise ValueError('transform rotation must be orthonormal')
    det = sum(r[0][i]*(r[1][(i+1)%3]*r[2][(i+2)%3]-r[1][(i+2)%3]*r[2][(i+1)%3]) for i in range(3))
    if abs(det-1)>1e-5:
        raise ValueError('transform rotation must be right handed')
    trace = sum(r[i][i] for i in range(3))
    if trace > 0:
        s = 2*math.sqrt(trace+1)
        q = [(r[2][1]-r[1][2])/s, (r[0][2]-r[2][0])/s, (r[1][0]-r[0][1])/s, s/4]
    else:
        i = max(range(3), key=lambda k:r[k][k]); j,k = (i+1)%3,(i+2)%3
        s = 2*math.sqrt(1+r[i][i]-r[j][j]-r[k][k])
        q = [0.,0.,0.,(r[k][j]-r[j][k])/s]
        q[i],q[j],q[k] = s/4,(r[i][j]+r[j][i])/s,(r[i][k]+r[k][i])/s
    return pose([r[0][3],r[1][3],r[2][3],*q])

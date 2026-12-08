"""Synthetic, standard-library-only semantic qualification fixtures."""

def point(text, needle, *, after=False):
    index = text.index(needle) + (len(needle) if after else 0)
    return {'line': text[:index].count('\n'), 'character': len(text[:index].rsplit('\n', 1)[-1])}


def fixture(profile):
    engine = profile.engine
    if engine == 'jdtls':
        text = ('class ZojPoint { int coordinate; }\npublic class Main {\n'
                ' static int zojSquare(int value) { return value * value; }\n'
                ' public static void main(String[] args) {\n'
                '  ZojPoint point = new ZojPoint();\n  point.coor\n'
                '  int result = zojSquare(3);\n }\n}\n')
        corrected = text.replace('point.coor\n', 'point.coordinate = 3;\n')
        completion, hover, expected = 'point.coor', 'zojSquare(3)', 'coordinate'
    elif engine == 'kotlin':
        text = ('data class ZojPoint(val coordinate: Int)\nfun zojSquare(value: Int): Int = value * value\n'
                'fun main() {\n val point = ZojPoint(3)\n point.coor\n val result = zojSquare(3)\n val bad: String = 1\n}\n')
        corrected = text.replace('point.coor\n', 'point.coordinate\n').replace('val bad: String = 1', 'val bad: String = "ok"')
        completion, hover, expected = 'point.coor', 'zojSquare(3)', 'coordinate'
    elif engine == 'typescript':
        arg = 'value: number' if profile.id == 'typescript' else 'value'
        bad = 'let bad: string = 1;' if profile.id == 'typescript' else '/** @type {string} */ let bad = 1;'
        text = f'function zojSquare({arg}) {{ return value * value; }}\nconst result = zojSquare(3);\nMath.sq\n{bad}\n'
        corrected = text.replace('Math.sq\n', 'Math.sqrt(4);\n').replace('= 1;', '= "ok";')
        completion, hover, expected = 'Math.sq', 'zojSquare(3)', 'sqrt'
    elif engine == 'roslyn':
        text = ('using System;\nclass ZojPoint { public int Coordinate; }\nclass Program {\n'
                ' static int ZojSquare(int value) { return value * value; }\n'
                ' static void Main() { var point = new ZojPoint();\n point.Coor\n var result = ZojSquare(3); }\n}\n')
        corrected = text.replace('point.Coor\n', 'point.Coordinate = 3;\n')
        completion, hover, expected = 'point.Coor', 'ZojSquare(3)', 'Coordinate'
    elif engine == 'gopls':
        text = ('package main\ntype ZojPoint struct { Coordinate int }\nfunc zojSquare(value int) int { return value * value }\n'
                'func main() {\n point := ZojPoint{}\n point.Coor\n _ = zojSquare(3)\n}\n')
        corrected = text.replace('point.Coor\n', 'point.Coordinate = 3\n')
        completion, hover, expected = 'point.Coor', 'zojSquare(3)', 'Coordinate'
    elif engine == 'rust-analyzer':
        text = ('struct ZojPoint { coordinate: i32 }\nfn zoj_square(value: i32) -> i32 { value * value }\n'
                'fn main() {\n let point = ZojPoint { coordinate: 3 };\n point.coor;\n let _result = zoj_square(3);\n}\n')
        corrected = text.replace('point.coor;', 'let _x = point.coordinate;')
        completion, hover, expected = 'point.coor', 'zoj_square(3)', 'coordinate'
    else:
        raise ValueError('Unknown extra fixture')
    return text, corrected, point(text, completion, after=True), point(text, hover), expected


def boundaries(profile):
    if profile.engine == 'jdtls':
        # Java 8 is --release 8 on JDK16, not Java16 API availability.
        return [('public class Main { public static void main(String[] args) { var x = java.util.List.of(1); } }\n', profile.id == 'java8'),
                ('public class Main { record ZojPoint(int x) {} public static void main(String[] args) {} }\n', profile.id == 'java8')]
    if profile.engine == 'typescript':
        return [('let x: string = 1;\n', True)] if profile.id == 'typescript' else []
    if profile.engine == 'roslyn':
        return [('class Program { static void Main() {} public required string Name { get; set; } }\n', True)]
    return []


def standard_fixture(profile):
    """Require SDK symbols as well as symbols declared in the current source."""
    examples = {
        'jdtls': ('public class Main { public static void main(String[] args) { java.util.ArrayList<Integer> items = new java.util.ArrayList<>(); items.addA } }\n', 'items.addA', 'addAll'),
        'kotlin': ('fun main() { val items = mutableListOf<Int>(); items.addA }\n', 'items.addA', 'addAll'),
        'roslyn': ('using System.Collections.Generic; class Program { static void Main() { var items = new List<int>(); items.AddR } }\n', 'items.AddR', 'AddRange'),
        'gopls': ('package main\nimport "strings"\nfunc main() { strings.HasP }\n', 'strings.HasP', 'HasPrefix'),
        'rust-analyzer': ('fn main() { let mut items = std::collections::VecDeque::<i32>::new(); items.push_b; }\n', 'items.push_b', 'push_back'),
    }
    if profile.engine not in examples:
        return None
    text, needle, expected = examples[profile.engine]
    return text, point(text, needle, after=True), expected

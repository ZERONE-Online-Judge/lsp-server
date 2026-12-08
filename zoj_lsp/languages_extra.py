"""Fixed single-file projects for non-C/Python submission families.

Every path and option comes from our immutable SDK and catalogue. No user's
project files, build scripts, plugins, package manager or network are accepted.
"""
import json
from pathlib import Path
from xml.sax.saxutils import escape

SDK = '/opt/zoj/toolchains'
NODE = SDK + '/node-v16.13.1'
JDKS = {'java8': SDK + '/jdk-16.0.1', 'java17': SDK + '/jdk-17',
        'java21': '/usr/local/lib/zoj-jdk', 'java25': SDK + '/jdk-25'}
KOTLIN = {'kotlin': (SDK + '/kotlin-1.9.10', SDK + '/jdk8', '1.9'),
          'kotlin24': (SDK + '/kotlin-2.4.21', '/usr/local/lib/zoj-jdk', '2.4')}
DOTNET_REF = SDK + '/dotnet-6.0.101/packs/Microsoft.NETCore.App.Ref/6.0.1/ref/net6.0'


def configuration(profile):
    result = {'engine': profile.engine, 'sourceName': profile.source_name,
              'arguments': ['python', '-m', 'zoj_lsp.engine_launch', profile.id]}
    if profile.engine == 'jdtls':
        release = {'java8': '1.8', 'java17': '17', 'java21': '21', 'java25': '25'}[profile.id]
        result.update(jdk=JDKS[profile.id], release=release, serverJdk=JDKS['java25'])
    elif profile.engine == 'kotlin':
        compiler, jdk, language = KOTLIN[profile.id]
        result.update(compiler=compiler, jdk=jdk, languageVersion=language, apiVersion=language,
                      serverJdk=JDKS['java25'], jvmTarget='1.8')
    elif profile.engine == 'typescript':
        result.update(node=NODE + '/bin/node', tsserver=NODE + '/lib/node_modules/typescript/lib/tsserver.js',
                      target='es5' if profile.id == 'typescript' else 'es2021', typesRoot=NODE + '/lib/node_modules/@types')
    elif profile.engine == 'roslyn':
        result.update(serverDotnet='/opt/zoj-lsp/dotnet-analysis/dotnet', targetFramework='net6.0',
                      languageVersion='10.0', referenceAssemblies=DOTNET_REF)
    elif profile.engine == 'gopls':
        result.update(go=SDK + '/go-1.25.1/bin/go', version='1.25.1')
    elif profile.engine == 'rust-analyzer':
        result.update(sysroot=SDK + '/rust-1.90.0', edition='2024',
                      sysrootSrc='/opt/zoj-lsp/rust-src/rust-src/lib/rustlib/src/rust/library')
    return result


def settings(profile):
    config = configuration(profile)
    if profile.engine == 'jdtls':
        return {'java': {'configuration': {'runtimes': [{'name': 'JavaSE-' + ('16' if profile.id == 'java8' else config['release']),
                                                       'path': config['jdk'], 'default': True}],
                                          'updateBuildConfiguration': 'disabled'},
                         'import': {'gradle': {'enabled': False}, 'maven': {'enabled': False}},
                         'autobuild': {'enabled': True}, 'saveActions': {'organizeImports': False},
                         'completion': {'guessMethodArguments': False, 'maxResults': 100},
                         'errors': {'incompleteClasspath': {'severity': 'error'}},
                         'referencesCodeLens': {'enabled': False}}}
    if profile.engine == 'typescript':
        return {'tsserver': {'path': config['tsserver'], 'maxTsServerMemory': 512},
                'preferences': {'includeCompletionsWithInsertText': False,
                                'includeCompletionsForModuleExports': True,
                                'includeCompletionsWithSnippetText': False},
                'hostInfo': 'ZOJ single-file editor',
                'disableAutomaticTypingAcquisition': True}
    if profile.engine == 'rust-analyzer':
        return {'rust-analyzer': {'cargo': {'buildScripts': {'enable': False}}, 'procMacro': {'enable': False},
                                 'check': {'enable': False}, 'checkOnSave': False,
                                 'cachePriming': {'enable': False}, 'numThreads': 2,
                                 'completion': {'snippets': {'custom': {}}}}}
    if profile.engine == 'gopls':
        return {'gopls': {'env': {'GOPROXY': 'off', 'GOSUMDB': 'off', 'GOTOOLCHAIN': 'local'},
                          'buildFlags': ['-mod=readonly'], 'completionBudget': '200ms',
                          'usePlaceholders': False, 'staticcheck': False, 'analyses': {},
                          'directoryFilters': ['-**/node_modules']}}
    return {}


def write_json(path, value):
    path.write_text(json.dumps(value, separators=(',', ':')) + '\n')


def prepare(profile, root):
    c = configuration(profile)
    if profile.engine == 'jdtls':
        (root / '.settings').mkdir()
        (root / '.project').write_text('<projectDescription><name>ZOJ</name><comment/><projects/><buildSpec>'
            '<buildCommand><name>org.eclipse.jdt.core.javabuilder</name><arguments/></buildCommand></buildSpec>'
            '<natures><nature>org.eclipse.jdt.core.javanature</nature></natures></projectDescription>')
        runtime = '16' if profile.id == 'java8' else c['release']
        (root / '.classpath').write_text('<classpath><classpathentry kind="src" path="" excluding="bin/"/>'
            '<classpathentry kind="con" path="org.eclipse.jdt.launching.JRE_CONTAINER/org.eclipse.jdt.internal.debug.ui.launcher.StandardVMType/JavaSE-' + runtime + '"/>'
            '<classpathentry kind="output" path="bin"/></classpath>')
        (root / '.settings/org.eclipse.jdt.core.prefs').write_text('eclipse.preferences.version=1\n' +
            '\n'.join('org.eclipse.jdt.core.compiler.' + key + '=' + value for key, value in
                      [('compliance', c['release']), ('source', c['release']), ('codegen.targetPlatform', c['release']),
                       ('release', 'enabled'), ('problem.enablePreviewFeatures', 'disabled')]) + '\n')
        (root / '.factorypath').write_text('<factorypath/>')
    elif profile.engine == 'kotlin':
        prepare_kotlin(root, c)
    elif profile.engine == 'typescript':
        write_json(root / ('tsconfig.json' if profile.id == 'typescript' else 'jsconfig.json'), {
            'compilerOptions': {'target': c['target'], 'module': 'commonjs', 'moduleResolution': 'node',
                                'allowJs': True, 'checkJs': profile.id == 'javascript',
                                'noEmit': True, 'strict': False, 'types': ['node'],
                                'typeRoots': [c['typesRoot']], 'skipLibCheck': True},
            'files': [profile.source_name], 'typeAcquisition': {'enable': False}})
    elif profile.engine == 'roslyn':
        refs = ''.join('<Reference Include="' + escape(p.stem) + '"><HintPath>' + escape(str(p)) +
                       '</HintPath><Private>false</Private></Reference>' for p in sorted(Path(DOTNET_REF).glob('*.dll')))
        if not refs:
            raise ValueError('Exact .NET 6 reference assemblies are absent')
        (root / 'Main.csproj').write_text('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup>'
            '<TargetFramework>net6.0</TargetFramework><LangVersion>10.0</LangVersion><OutputType>Exe</OutputType>'
            '<EnableDefaultCompileItems>false</EnableDefaultCompileItems><DisableImplicitFrameworkReferences>true</DisableImplicitFrameworkReferences>'
            '<UseAppHost>false</UseAppHost><EnableNETAnalyzers>false</EnableNETAnalyzers><ImplicitUsings>disable</ImplicitUsings>'
            '<NuGetAudit>false</NuGetAudit><RestoreIgnoreFailedSources>false</RestoreIgnoreFailedSources>'
            '</PropertyGroup><ItemGroup><Compile Include="Main.cs"/>' + refs + '</ItemGroup></Project>')
        (root / 'NuGet.Config').write_text('<configuration><packageSources><clear/></packageSources></configuration>')
    elif profile.engine == 'gopls':
        (root / 'go.mod').write_text('module zoj.local/submission\n\ngo 1.25.1\n')
    elif profile.engine == 'rust-analyzer':
        write_json(root / 'rust-project.json', {'sysroot': c['sysroot'], 'sysroot_src': c['sysrootSrc'],
            'crates': [{'root_module': str(root / profile.source_name), 'edition': '2024', 'deps': [],
                        'cfg': [], 'env': {}, 'is_workspace_member': True}]})


def prepare_kotlin(root, config):
    """Import a trusted JSON project; never run Gradle, Maven or compiler plugins."""
    compiler, jdk = config['compiler'], config['jdk']
    jars = [Path(compiler) / 'lib' / name for name in ('kotlin-stdlib.jar', 'kotlin-stdlib-jdk7.jar', 'kotlin-stdlib-jdk8.jar', 'annotations-13.0.jar')]
    if not jars[0].is_file():
        raise ValueError('Exact Kotlin standard library is absent')
    libs = [{'name': p.stem, 'level': 'project', 'module': None, 'type': None,
             'roots': [{'path': str(p), 'type': 'CLASSES', 'inclusionOptions': 'root_itself'}],
             'excludedRoots': [], 'properties': None} for p in jars if p.is_file()]
    sdk_roots = ([{'url': 'jar://' + jdk + '/jre/lib/rt.jar!/', 'type': 'CLASSES'}] if config['languageVersion'] == '1.9'
                 else [{'url': 'jrt://' + jdk + '!/java.base', 'type': 'CLASSES'}])
    kotlin = {'name': 'Kotlin', 'sourceRoots': [str(root)], 'configFileItems': [], 'module': 'main', 'useProjectSettings': False,
              'implementedModuleNames': [], 'dependsOnModuleNames': [], 'additionalVisibleModuleNames': [],
              'productionOutputPath': None, 'testOutputPath': None, 'sourceSetNames': [], 'isTestModule': False,
              'externalProjectId': '', 'isHmppEnabled': False, 'pureKotlinSourceFolders': [],
              'scriptTemplates': None, 'scriptTemplatesClasspath': None, 'outputDirectoryForJsLibraryFiles': None,
              'externalSystemRunTasks': [], 'flushNeeded': False,
              'compilerArguments': 'J' + json.dumps({'languageVersion': config['languageVersion'], 'apiVersion': config['apiVersion'],
                                                     'jvmTarget': '1.8', 'jdkHome': jdk, 'noStdlib': True,
                                                     'classpath': ':'.join(str(p) for p in jars if p.is_file())}),
              'additionalArguments': None, 'targetPlatform': 'JVM 1.8', 'version': 5, 'kind': 'default'}
    write_json(root / 'workspace.json', {'modules': [{'name': 'main', 'type': 'JAVA_MODULE',
        'dependencies': [{'type': 'moduleSource'}, {'type': 'sdk', 'name': 'ZOJ', 'kind': 'JavaSDK'}] +
                        [{'type': 'library', 'name': lib['name'], 'scope': 'compile', 'isExported': False} for lib in libs],
        'contentRoots': [{'path': str(root), 'excludedPatterns': [], 'excludedUrls': [],
                          'sourceRoots': [{'path': str(root), 'type': 'java-source', 'packagePrefix': '',
                                           'generated': False, 'relativeOutputPath': ''}]}]}],
        'libraries': libs, 'sdks': [{'name': 'ZOJ', 'type': 'JavaSDK', 'version': '1.8' if config['languageVersion'] == '1.9' else '21',
                                   'homePath': jdk, 'roots': sdk_roots, 'additionalData': '<additional />'}], 'kotlinSettings': [kotlin],
        'javaSettings': [{'module': 'main', 'languageLevelId': 'JDK_1_8', 'inheritedCompilerOutput': False, 'excludeOutput': True, 'manifestAttributes': {}}], 'externalSystem': 'ZOJ'})

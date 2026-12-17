#import "PythonBridge.h"
#import <Python/Python.h>

@implementation PythonBridge

static BOOL sServerStarted = NO;

+ (NSString *)documentsRootPath {
    NSArray<NSString *> *paths = NSSearchPathForDirectoriesInDomains(NSDocumentDirectory, NSUserDomainMask, YES);
    return paths.firstObject ?: NSTemporaryDirectory();
}

+ (void)prepareWorkspaceDirectories:(NSString *)docsRoot {
    NSFileManager *fm = [NSFileManager defaultManager];
    NSArray<NSString *> *subs = @[@"res goc", @"source", @"SkinLibrary", @"output"];
    for (NSString *sub in subs) {
        NSString *full = [docsRoot stringByAppendingPathComponent:sub];
        [fm createDirectoryAtPath:full withIntermediateDirectories:YES attributes:nil error:nil];
    }

    NSString *readmePath = [docsRoot stringByAppendingPathComponent:@"HUONG_DAN_NHANH.txt"];
    if (![fm fileExistsAtPath:readmePath]) {
        NSString *guide =
            @"AoV Mod Skin Porter - Huong dan nhanh tren iPhone:\n"
            @"1. Chep thu muc 'Resources' (res goc 1.64.1) vao thu muc 'res goc' ben canh.\n"
            @"2. Mo app ModSkinPorter -> Tab 3 -> chon All Skin -> bam Xuat Du an.\n"
            @"3. Bam 'Tai / Gui Resources.zip sang app 3105' de cai vao Lien Quan!\n";
        [guide writeToFile:readmePath atomically:YES encoding:NSUTF8StringEncoding error:nil];
    }

    NSString *resHint = [[docsRoot stringByAppendingPathComponent:@"res goc"]
                         stringByAppendingPathComponent:@"CHEP_THU_MUC_Resources_VAO_DAY.txt"];
    if (![fm fileExistsAtPath:resHint]) {
        [@"Chep thu muc Resources/1.64.1 vao thu muc nay.\n"
         writeToFile:resHint atomically:YES encoding:NSUTF8StringEncoding error:nil];
    }
}

+ (void)startServerWithCompletion:(void (^)(NSInteger port, NSString * _Nullable errorMessage))completion {
    if (sServerStarted) {
        dispatch_async(dispatch_get_main_queue(), ^{
            completion(18641, nil);
        });
        return;
    }
    sServerStarted = YES;

    NSString *bundlePath = [[NSBundle mainBundle] bundlePath];
    NSString *execPath = [[NSBundle mainBundle] executablePath];
    NSString *resourcePath = [[NSBundle mainBundle] resourcePath];
    NSString *docsRoot = [self documentsRootPath];
    [self prepareWorkspaceDirectories:docsRoot];

    NSString *appPyDir = [resourcePath stringByAppendingPathComponent:@"app"];
    NSString *pyHome = [resourcePath stringByAppendingPathComponent:@"python"];
    NSString *pyStdlib = [pyHome stringByAppendingPathComponent:@"stdlib"];
    NSString *pyDynload = [pyStdlib stringByAppendingPathComponent:@"lib-dynload"];

    NSString *zstdFwk = [bundlePath stringByAppendingPathComponent:@"Frameworks/libzstd.framework/libzstd"];
    NSString *zstdDylib = [bundlePath stringByAppendingPathComponent:@"Frameworks/libzstd.dylib"];
    NSString *zstdLib = [[NSFileManager defaultManager] fileExistsAtPath:zstdFwk] ? zstdFwk : zstdDylib;
    NSString *zstdDict = [appPyDir stringByAppendingPathComponent:@"bin/bytesDict_0b4355e7.dict"];

    setenv("AOV_IOS_APP", "1", 1);
    setenv("AOV_DATA_ROOT", docsRoot.UTF8String, 1);
    setenv("AOV_ZSTD_LIB", zstdLib.UTF8String, 1);
    setenv("AOV_ZSTD_DICT", zstdDict.UTF8String, 1);
    setenv("PYTHONUTF8", "1", 1);
    setenv("PYTHONDONTWRITEBYTECODE", "1", 1);

    NSThread *pyThread = [[NSThread alloc] initWithBlock:^{
        PyStatus status;
        PyPreConfig preconfig;
        PyPreConfig_InitIsolatedConfig(&preconfig);
        preconfig.utf8_mode = 1;
        status = Py_PreInitialize(&preconfig);
        if (PyStatus_Exception(status)) {
            NSString *msg = [NSString stringWithFormat:@"Py_PreInitialize failed: %s", status.err_msg ?: "unknown"];
            dispatch_async(dispatch_get_main_queue(), ^{ completion(0, msg); });
            return;
        }

        PyConfig config;
        PyConfig_InitIsolatedConfig(&config);
        config.write_bytecode = 0;
        config.install_signal_handlers = 0;
        config.module_search_paths_set = 1;

        PyConfig_SetBytesString(&config, &config.home, pyHome.UTF8String);
        if (execPath) {
            PyConfig_SetBytesString(&config, &config.executable, execPath.UTF8String);
        }

        wchar_t *wStdlib = Py_DecodeLocale(pyStdlib.UTF8String, NULL);
        wchar_t *wDynload = Py_DecodeLocale(pyDynload.UTF8String, NULL);
        wchar_t *wAppDir = Py_DecodeLocale(appPyDir.UTF8String, NULL);
        if (wStdlib) { PyWideStringList_Append(&config.module_search_paths, wStdlib); PyMem_RawFree(wStdlib); }
        if (wDynload) { PyWideStringList_Append(&config.module_search_paths, wDynload); PyMem_RawFree(wDynload); }
        if (wAppDir) { PyWideStringList_Append(&config.module_search_paths, wAppDir); PyMem_RawFree(wAppDir); }

        status = Py_InitializeFromConfig(&config);
        PyConfig_Clear(&config);
        if (PyStatus_Exception(status)) {
            NSString *msg = [NSString stringWithFormat:@"Py_InitializeFromConfig failed: %s", status.err_msg ?: "unknown"];
            dispatch_async(dispatch_get_main_queue(), ^{ completion(0, msg); });
            return;
        }

        NSString *bootScript =
            @"import sys, traceback\n"
             "sys._aov_err = ''\n"
             "sys._aov_port = 0\n"
             "try:\n"
             "    import threading\n"
             "    import server\n"
             "    port = server.find_free_port(18641)\n"
             "    httpd = server.ThreadingHTTPServer(('127.0.0.1', port), server.Handler)\n"
             "    sys._aov_port = port\n"
             "    t = threading.Thread(target=httpd.serve_forever, daemon=True)\n"
             "    t.start()\n"
             "except Exception:\n"
             "    sys._aov_err = traceback.format_exc()\n";

        PyRun_SimpleString(bootScript.UTF8String);

        NSInteger port = 0;
        NSString *pyErr = nil;
        PyObject *sysMod = PyImport_ImportModule("sys");
        if (sysMod) {
            PyObject *pObj = PyObject_GetAttrString(sysMod, "_aov_port");
            if (pObj && PyLong_Check(pObj)) {
                port = (NSInteger)PyLong_AsLong(pObj);
            }
            Py_XDECREF(pObj);

            PyObject *eObj = PyObject_GetAttrString(sysMod, "_aov_err");
            if (eObj && PyUnicode_Check(eObj)) {
                const char *utf8 = PyUnicode_AsUTF8(eObj);
                if (utf8 && strlen(utf8) > 0) {
                    pyErr = [NSString stringWithUTF8String:utf8];
                }
            }
            Py_XDECREF(eObj);
            Py_DECREF(sysMod);
        }

        if (port <= 0 || pyErr != nil) {
            NSString *finalErr = pyErr ?: @"Khong lay duoc cong HTTP (sys._aov_port == 0).";
            dispatch_async(dispatch_get_main_queue(), ^{
                completion(0, finalErr);
            });
            return;
        }

        PyEval_SaveThread();

        dispatch_async(dispatch_get_main_queue(), ^{
            completion(port, nil);
        });
    }];
    pyThread.stackSize = 8 * 1024 * 1024;
    pyThread.name = @"AoVModSkinPorterPython";
    [pyThread start];
}

@end

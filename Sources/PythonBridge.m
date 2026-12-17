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
    NSString *resourcePath = [[NSBundle mainBundle] resourcePath];
    NSString *docsRoot = [self documentsRootPath];
    [self prepareWorkspaceDirectories:docsRoot];

    NSString *appPyDir = [resourcePath stringByAppendingPathComponent:@"app"];
    NSString *pyHome = [resourcePath stringByAppendingPathComponent:@"python"];
    NSString *pyStdlib = [pyHome stringByAppendingPathComponent:@"stdlib"];
    NSString *pyDynload = [pyStdlib stringByAppendingPathComponent:@"lib-dynload"];
    NSString *zstdLib = [bundlePath stringByAppendingPathComponent:@"Frameworks/libzstd.dylib"];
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
        config.module_search_paths_set = 1;

        PyConfig_SetBytesString(&config, &config.home, pyHome.UTF8String);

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
            @"import sys, threading\n"
             "import server\n"
             "port = server.find_free_port(18641)\n"
             "httpd = server.ThreadingHTTPServer(('127.0.0.1', port), server.Handler)\n"
             "sys._aov_port = port\n"
             "t = threading.Thread(target=httpd.serve_forever, daemon=True)\n"
             "t.start()\n";

        int rc = PyRun_SimpleString(bootScript.UTF8String);
        if (rc != 0) {
            dispatch_async(dispatch_get_main_queue(), ^{
                completion(0, @"Khởi chạy máy chủ Python thất bại (kiểm tra Console log).");
            });
            return;
        }

        PyObject *sysMod = PyImport_ImportModule("sys");
        NSInteger port = 18641;
        if (sysMod) {
            PyObject *pObj = PyObject_GetAttrString(sysMod, "_aov_port");
            if (pObj && PyLong_Check(pObj)) {
                port = (NSInteger)PyLong_AsLong(pObj);
            }
            Py_XDECREF(pObj);
            Py_DECREF(sysMod);
        }

        // Release GIL so Python worker threads can handle HTTP requests concurrently
        PyEval_SaveThread();

        dispatch_async(dispatch_get_main_queue(), ^{
            completion(port, nil);
        });
    }];
    // Give Python thread 8 MB stack (safe for deep XML / UnityFS recursion on iOS)
    pyThread.stackSize = 8 * 1024 * 1024;
    pyThread.name = @"AoVModSkinPorterPython";
    [pyThread start];
}

@end

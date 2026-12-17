#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

@interface PythonBridge : NSObject

/// Ensure Documents/{res goc, res mod, output, source, SkinLibrary} + visible files exist immediately
/// so Apple Files (Tep -> Tren iPhone cua toi -> ModSkinPorter) displays them right away.
+ (void)ensureWorkspaceNow;

/// Boot embedded CPython 3.12 + local ModSkinPorter HTTP server on a background thread.
/// Calls `completion(port, errorMessage)` on the main queue once the server is listening.
+ (void)startServerWithCompletion:(void (^)(NSInteger port, NSString * _Nullable errorMessage))completion;

/// App Documents root directory (visible in Apple Files app).
+ (NSString *)documentsRootPath;

@end

NS_ASSUME_NONNULL_END

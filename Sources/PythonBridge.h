#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

@interface PythonBridge : NSObject

/// Boot embedded CPython 3.12 + local ModSkinPorter HTTP server on a background thread.
/// Calls `completion(port, errorMessage)` on the main queue once the server is listening.
+ (void)startServerWithCompletion:(void (^)(NSInteger port, NSString * _Nullable errorMessage))completion;

/// App Documents root directory (visible in Apple Files app).
+ (NSString *)documentsRootPath;

@end

NS_ASSUME_NONNULL_END

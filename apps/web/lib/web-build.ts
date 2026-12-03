// Next substitutes this in both the browser bundle and the standalone server.
export const webBuildId = process.env.NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_ID;
export const webBuildVersion = process.env.NEXT_PUBLIC_TRADING_MAX_WEB_VERSION;
export const webBuildCommit = process.env.NEXT_PUBLIC_TRADING_MAX_WEB_COMMIT;
export const webBuildTime = process.env.NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_TIME;
export const webBuildHeader = "x-trading-max-web-build";

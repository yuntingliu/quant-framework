const { extract } = require('tar')

// node-gyp passes the no-file form as the last stage of stream.pipeline().
exports.extract = options => options.file
  ? extract(options)
  : input => extract({ ...options, input })

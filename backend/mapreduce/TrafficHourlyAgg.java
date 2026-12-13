import java.io.IOException;
import org.apache.hadoop.conf.Configuration;
import org.apache.hadoop.fs.Path;
import org.apache.hadoop.io.LongWritable;
import org.apache.hadoop.io.Text;
import org.apache.hadoop.mapreduce.Job;
import org.apache.hadoop.mapreduce.Mapper;
import org.apache.hadoop.mapreduce.Reducer;
import org.apache.hadoop.mapreduce.lib.input.FileInputFormat;
import org.apache.hadoop.mapreduce.lib.output.FileOutputFormat;

/**
 * JOB-2311: traffic_hourly_agg
 * 分布式统计每日每小时各区域（及全国 all）的下行+上行总流量字节数，
 * 支撑运营总览 24h 曲线、上期对比曲线及 7天x24小时 热力图。
 *
 * 输入 CSV 列 (hdfs:///telco/ods/province_cdr/):
 *   0:date, 1:hour, 2:region, 3:province, 4:generation, 5:biz_type, 6:traffic_bytes, 7:users
 * 输出 TSV (hdfs:///telco/agg/hourly/):
 *   date \t hour \t region \t total_bytes \t total_users
 */
public class TrafficHourlyAgg {

    public static class HourlyMapper extends Mapper<LongWritable, Text, Text, Text> {
        private final Text outKey = new Text();
        private final Text outVal = new Text();

        @Override
        protected void map(LongWritable key, Text value, Context context)
                throws IOException, InterruptedException {
            String line = value.toString().trim();
            if (line.isEmpty() || line.startsWith("date,")) {
                return;
            }
            String[] cols = line.split(",");
            if (cols.length < 8) {
                return;
            }
            String dt = cols[0];
            String hr = cols[1];
            String region = cols[2];
            String bytesStr = cols[6];
            String usersStr = cols[7];

            outVal.set(bytesStr + "," + usersStr);
            // 分大区聚合
            outKey.set(dt + "\t" + hr + "\t" + region);
            context.write(outKey, outVal);
            // 全国口径同步聚合
            outKey.set(dt + "\t" + hr + "\tall");
            context.write(outKey, outVal);
        }
    }

    public static class HourlyCombiner extends Reducer<Text, Text, Text, Text> {
        private final Text outVal = new Text();

        @Override
        protected void reduce(Text key, Iterable<Text> values, Context context)
                throws IOException, InterruptedException {
            long sumBytes = 0L;
            long sumUsers = 0L;
            for (Text t : values) {
                String[] p = t.toString().split(",");
                sumBytes += Long.parseLong(p[0]);
                sumUsers += Long.parseLong(p[1]);
            }
            outVal.set(sumBytes + "," + sumUsers);
            context.write(key, outVal);
        }
    }

    public static class HourlyReducer extends Reducer<Text, Text, Text, Text> {
        private final Text outVal = new Text();

        @Override
        protected void reduce(Text key, Iterable<Text> values, Context context)
                throws IOException, InterruptedException {
            long sumBytes = 0L;
            long sumUsers = 0L;
            for (Text t : values) {
                String[] p = t.toString().split(",");
                sumBytes += Long.parseLong(p[0]);
                sumUsers += Long.parseLong(p[1]);
            }
            outVal.set(sumBytes + "\t" + sumUsers);
            context.write(key, outVal);
        }
    }

    public static void main(String[] args) throws Exception {
        if (args.length < 2) {
            System.err.println("Usage: TrafficHourlyAgg <input_hdfs_path> <output_hdfs_path>");
            System.exit(1);
        }
        Configuration conf = new Configuration();
        Job job = Job.getInstance(conf, "JOB-2311:traffic_hourly_agg");
        job.setJarByClass(TrafficHourlyAgg.class);
        job.setMapperClass(HourlyMapper.class);
        job.setCombinerClass(HourlyCombiner.class);
        job.setReducerClass(HourlyReducer.class);
        job.setOutputKeyClass(Text.class);
        job.setOutputValueClass(Text.class);

        FileInputFormat.addInputPath(job, new Path(args[0]));
        FileOutputFormat.setOutputPath(job, new Path(args[1]));
        System.exit(job.waitForCompletion(true) ? 0 : 1);
    }
}
